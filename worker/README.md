# epic-bot · Cloudflare Worker 版

把 Telegram 指令层从本机 systemd 搬到 Cloudflare Workers：无进程、无保活、自带 HTTPS 入口和精确 cron。

## 架构

```
Telegram ──webhook /tg──▶ Worker ──dispatch──▶ GitHub Actions（领取）
                            │
                            ├──fetch──▶ Epic 公共接口（/free）
                            └──fetch──▶ raw.githubusercontent（/claimed）
Worker Cron ──dispatch──▶ GitHub Actions（16:15 UTC 周四 + 假日每日 16:10 UTC）
```

## 指令

| 指令 | 说明 |
|---|---|
| `/free` | 本周免费游戏 |
| `/claimed` | 已领取台账（可加关键词过滤） |
| `/accounts` | 按账号汇总：每个账号领了几款、最近一次 |
| `/claim` | 触发领取（precheck 去重 + 60s 冷却） |
| `/claim force` | 强制重跑 |
| `/claim 账号` | 只领指定账号（邮箱或片段，传给 workflow 的 `account` 输入） |
| `/status` | 最近一次运行 |
| `/logs` `/logs err` | 日志尾部 / 只看错误 |
| `/cancel` | 取消运行中的任务 |
| `/help` | 帮助 |

中文别名同样可用。

`/account` 不在此版本：写 GitHub secret 需要 libsodium sealed box，保留在本机 bot。

## 部署

```bash
cd worker
npm install

# 1. 登录（浏览器 OAuth，2 分钟内点 Allow）
npx wrangler login

# 2. KV 命名空间（已创建则跳过）
npx wrangler kv namespace create EPIC_BOT_KV
# 把返回的 id 填进 wrangler.toml

# 3. secrets
npx wrangler secret put TG_TOKEN
npx wrangler secret put TG_SECRET
npx wrangler secret put GH_TOKEN   # 需要 Actions: Read and write

# 4. 部署
npx wrangler deploy
# → https://epic-bot.<你的子域>.workers.dev

# 5. 切 webhook（先 webhook 再停本机，避免空窗）
curl -X POST "https://api.telegram.org/bot$TG_TOKEN/setWebhook" \
  -d "url=https://epic-bot.<你的子域>.workers.dev/tg" \
  -d "secret_token=$TG_SECRET" \
  -d 'allowed_updates=["message"]' \
  -d "drop_pending_updates=false"

# 6. 停本机 bot
systemctl --user disable --now epic-bot epic-bot-watchdog.timer
```

## 本地调试

```bash
cp ../bot/.env .dev.vars      # 需要 TG_TOKEN / TG_SECRET / GH_TOKEN
npx wrangler dev --port 8787
curl -X POST http://127.0.0.1:8787/tg \
  -H "X-Telegram-Bot-Api-Secret-Token: $TG_SECRET" \
  -H 'Content-Type: application/json' \
  -d '{"update_id":1,"message":{"message_id":1,"chat":{"id":你的id},"text":"/free"}}'
```

## 回滚到本机版

```bash
curl -X POST "https://api.telegram.org/bot$TG_TOKEN/deleteWebhook"
systemctl --user enable --now epic-bot epic-bot-watchdog.timer
```

## 注意

- `GH_TOKEN` 必须带 `Actions: Read and write`，Worker 没有本机 `gh` 兜底
- webhook 需要 `X-Telegram-Bot-Api-Secret-Token` 校验（已实现，错误返回 403）
- `update_id` 写 KV 去重（TTL 1h），Telegram 重推不会重复执行
- KV 免费额度 1000 写/天，正常用量远低于上限
