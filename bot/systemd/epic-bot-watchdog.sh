#!/usr/bin/env bash
# epic-bot watchdog：心跳超过 15 分钟没更新就重启 bot
set -u

f="$HOME/.local/state/epic-bot/heartbeat"
now=$(date +%s)
ts=$(cat "$f" 2>/dev/null || echo 0)
age=$((now - ts))

if [ "$age" -gt 900 ]; then
  echo "heartbeat stale (${age}s), restarting epic-bot"
  systemctl --user restart epic-bot.service
else
  echo "heartbeat ok (${age}s)"
fi
