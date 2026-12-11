# Telegram 机器人（可选）

用手机在 Telegram 里控制这个仓库的领取任务：查本周免费、触发领取、看运行状态、翻日志、改账号。

**默认用 long polling**：不需要域名、不需要公网 IP、不需要内网穿透。只要机器能出网就能用。

---

## 指令

| 指令 | 中文别名 | 作用 |
| --- | --- | --- |
| `/free` | `/免费` | 查本周免费游戏（匿名接口，不登录、零风控） |
| `/claimed` | `/已领` | 查看 `claimed-games.txt` 台账；带关键词可过滤 |
| `/accounts` | `/账户` | 按账号汇总：每个账号领了几款、最近一次 |
| `/claim` | `/领取` | 触发领取；已领过会自动跳过 |
| `/claim force` | | 强制重跑，无视「已领过」判断 |
| `/status` | `/状态` | 最近一次运行的状态、结论、链接 |
| `/logs` | `/日志` | 最近一次运行的日志尾部 60 行 |
| `/logs err` | `/日志 错误` | 只挑 `ERROR` / `WARNING` |
| `/cancel` | `/取消` | 取消正在运行的任务 |
| `/account` | `/账号` | 列出已配置的 Epic 账号（打码显示） |
| `/account add 邮箱 密码` | | 增加一个账号 |
| `/account del 序号或邮箱` | | 删除一个账号 |
| `/account set 邮箱 密码` | | 清空后只保留这一个 |
| `/help` | `/帮助` | 帮助 |

多账号一次性配好后，每次领取会在**同一次运行里串行**执行，`JOB_TIMEOUT_MINUTES` 会按账号数自动调大（`max(60, 30 × 账号数)`）。

### 已领过就跳过

`/claim` 触发前会先判断一次，避免白跑 15–20 分钟：

1. 匿名拉免费列表（不登录，约 0.5 秒）；没有可领的就直接回「本周没有可领取的免费游戏」
2. 有任务正在跑 → 回「已有任务在跑」，不排队
3. 最近一次运行 `success`、时间晚于本批游戏上架时间、且日志里有 `already in library` / `confirmed` → 回「本周已经领过了」

**任何一步判断失败都按「照常触发」处理**（fail-open）。宁可多跑一次，也不会因为检查出错而漏领。确实想重跑就发 `/claim force`。

---

## 安装

要求：Python 3.9+（**只用标准库**，不需要 pip install），本机已登录 `gh`。

```bash
cd bot
cp .env.example .env
chmod 600 .env
# 编辑 .env，填 TG_TOKEN / GH_TOKEN / ALLOWED_CHAT_ID
python3 bot.py
```

看到下面这行就成功了：

```
polling as @你的bot (long polling, no tunnel needed)
```

### 开机自启（Linux，systemd user）

```bash
mkdir -p ~/.config/systemd/user ~/.cache
cp systemd/epic-bot.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now epic-bot
loginctl enable-linger $USER        # 不登录也启动
systemctl --user status epic-bot
```

> `epic-bot.service` 里的 `WorkingDirectory` / `ExecStart` 是示例路径，按实际位置改。

---

## 取 `ALLOWED_CHAT_ID`

给 bot 发一句 `/start`，然后：

```bash
curl -s "https://api.telegram.org/bot<你的TG_TOKEN>/getUpdates" | grep -o '"chat":{"id":[-0-9]*'
```

私聊是正数，群/频道是负数。

---

## GitHub PAT 权限

机器人需要的权限：

| 用途 | 权限 |
| --- | --- |
| `/status` `/logs` | Actions: Read |
| `/claim` `/cancel` | Actions: **Read and write** |
| `/account` 增删账号 | Secrets: **Read and write** |

如果 PAT 缺写权限，脚本会**自动降级**到本机 `gh` 登录态（keyring）重试一次，日志里会打印：

```
[gh] PAT 无权 POST /repos/.../dispatches (403)，改用本机 gh 登录态
```

所以「PAT 只读 + 本机 gh 已登录」也能跑，但换机器时记得 `gh auth login`。

---

## 账号是怎么存的

- 云端：`EPIC_ACCOUNTS` Secret，格式 `邮箱:密码`，每行一个（项目原生支持的多账号格式）
- 本地：`bot/.accounts.json`（权限 600）

**GitHub Secret 只能写不能读**，所以要能在 Telegram 里增删账号，本地必须留一份。含密码的那条消息在 `/account add` 处理完会被自动删除（`deleteMessage`），删不掉时会提示你手动删。

`.env` 和 `.accounts.json` 都已在 `.gitignore` 里，不会被提交。

---

## 日志是怎么取的

GitHub 的 job 日志接口返回 **302 跳转到 Azure Blob**。直接跟随跳转、把 `Authorization` 头带过去会被拒：

```
401 Server failed to authenticate the request
```

所以 `fetch_run_log()` 分两步：先拦住 302 拿 `Location`，再**不带任何凭据**去取那个临时签名地址。

---

## 可选：改用 webhook

有公网 HTTPS 入口（比如 Cloudflare Tunnel + 自己的域名）时：

```bash
# .env 里设 BOT_MODE=webhook
./setwebhook.sh bot.example.com
```

webhook 模式下 `setWebhook` 会占用 bot 的更新通道，`getUpdates` 会报 `Conflict`——这时必须删掉 webhook 才能退回轮询：

```bash
curl -s "https://api.telegram.org/bot$TG_TOKEN/deleteWebhook?drop_pending_updates=false"
```

没有域名就别折腾隧道，`poll` 模式完全够用。
