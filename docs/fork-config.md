# 本 fork 的部署配置

这份文档记录本仓库相对上游的改动、实际生效的配置项和运维口径。**不含任何真实凭据**，可直接公开。

---

## 一、相对上游的改动

| 提交 | 作用 |
| --- | --- |
| `8c20b3f` | `Upload runtime artifacts` 加 `continue-on-error`：hCaptcha 题目目录名可能含 `?`，会让上传报错并把整个 run 判为失败 |
| `71202dc` / `d6f5f47` | 新增 `gate` job 与节假日每日 cron：12/10–01/10 每天 00:10 跑一次，其余日期自动跳过 |
| `ee123cc` | 新增 `bot/`：Telegram 指令机器人（纯标准库，long polling） |

---

## 二、必填配置

路径：`Settings → Secrets and variables → Actions`

### Secrets（敏感，只能写不能读）

| 名称 | 示例 | 说明 |
| --- | --- | --- |
| `EPIC_EMAIL` | `you@example.com` | 单账号邮箱 |
| `EPIC_PASSWORD` | `********` | 单账号密码 |
| `EPIC_ACCOUNTS` | `a@x.com:pass1`<br>`b@x.com:pass2` | **多账号**，每行 `邮箱:密码`；设置且全部合法时优先于单账号 |
| `GLM_API_KEY` | `xxxx.yyyy` | 智谱 API Key，验证码识别用 |
| `GLM_BASE_URL` | `https://open.bigmodel.cn/api/paas/v4` | 走 Secret 而不是 Variable |
| `TELEGRAM_BOT_TOKEN` | `123456:AA...` | 领取结果通知 |
| `TELEGRAM_CHAT_ID` | `123456789` | **数字 ID**，不是 bot 用户名 |
| `EPIC_TOTP_SECRET` | Base32 | 仅当 Epic 开了**验证器 App** 2FA 时才需要 |
| `BROWSER_PROXY` | `socks5://u:p@h:p` | 可选。云 IP 被 Cloudflare 拦时使用 |

### Variables（非敏感）

| 名称 | 值 | 说明 |
| --- | --- | --- |
| `LLM_PROVIDER` | `glm` | 也可 `gemini`，但要换成 `GEMINI_API_KEY` |
| `GLM_MODEL` | `glm-4.6v` | 不要用 `glm-4.6v-flash`，高峰期常报「访问量过大」 |
| `JOB_TIMEOUT_MINUTES` | `60` | 多账号时按 `30 × 账号数` 调大 |

> `LLM_PROVIDER`、`*_MODEL` 放 Variables，日志里才会正常显示模型名；放 Secrets 会被 GitHub 打成 `***`。

---

## 三、定时策略

`.github/workflows/epic-gamer.yml`

```yaml
# 定时已迁移到 Cloudflare Worker（见 worker/README.md）
on:
  workflow_dispatch:   # bot / Worker Cron 触发
```

> Epic 周免在**周四 16:00 UTC（美东 11:00）**刷新。原 GitHub cron `20 15 * * 4`（15:20 UTC）其实早于刷新 40 分钟，已废弃。
>
> GitHub 的 `schedule` 会排队延迟（本仓库实测两次延迟约 16 小时），因此定时改由 Worker Cron 精确触发：
>
> - `15 16 * * 4`：周四 16:15 UTC 领周免
> - `10 16 * * *`：假日窗口每日 16:10 UTC
>
> 想回退到 GitHub 定时，把 workflow 里注释掉的 `schedule:` 恢复即可。

`gate` job 先判断当天是否在 **12/10 – 次年 01/10**（UTC）之间：

- 在窗口内 → 每日 cron 照常领取（Epic 冬季特卖每天换一款）
- 窗口外 → 输出 `run=false`，主 job 直接跳过，不登录、不消耗时间

调整窗口只需改 `gate` 里这两处数字（`月日` 去前导零）：

```bash
if [ "$today" -ge 1210 ] || [ "$today" -le 110 ]; then
```

---

## 四、Telegram 机器人

详见 [`bot/README.md`](../bot/README.md)。默认 long polling，不需要域名或内网穿透。

```
/free      查本周免费（匿名接口，不登录）
/claimed   查看已领取台账（每个账号，按账号+游戏去重）
/accounts  按账号汇总（每个账号领了几款、最近一次）
/claim     触发领取
/status    最近一次运行
/logs      日志尾部；/logs err 只看错误
/cancel    取消运行
/account   账号增删（同步 EPIC_ACCOUNTS）
```

### 已领取台账 `claimed-games.txt`

每次 run 结束后由 workflow 把本轮结果追加到仓库根目录的 `claimed-games.txt` 并自动提交：

```
# date | account | game | status | url
2026-12-11 16:14 | yi***@gmail.com | Skull and Bones Deluxe Edition | 已领取 | https://store.epicgames.com/...
```

- `account` 是脱敏邮箱，多账号时一个账号一组
- `status`：`已领取`（本轮新领）/ `已在库`（之前就有）
- 去重键：`账号 + 游戏 URL`，重跑不会重复写
- 写入实现：`app/claim_ledger.py`，在 `app/deploy.py` 的 `_record_claims_to_ledger()` 调用
- 提交步骤：workflow 末尾 `Record claimed games ledger`，`continue-on-error`，推送失败不影响领取结论

---

## 五、故障对照表

| 日志特征 | 原因 | 处理 |
| --- | --- | --- |
| `two_factor_authentication.required` + `twoFactorMethod: email` | 账号开了邮箱 2FA | 本项目不支持邮箱验证码，需关闭 2FA |
| `twoFactorMethod: epicapp` | 开了 Epic App 推播核准 | 同上；App 推播无法自动批准 |
| `Could not find Epic authenticator 2FA code input` | MFA 页面没有输入框 | 同上 |
| `One more step` / `Cloudflare` 截图 | 云 IP 被 CF 风控 | 配 `BROWSER_PROXY` 换出口 IP |
| `isloggedin=false after authentication` | 商店登录态没接上，常伴随 CF 拦截 | 先解决 CF |
| `sessionInvalidated=true` | 改过密码/2FA，旧会话被作废 | 一次性状态，重跑即可 |
| `Unauthorized` / `Resource not accessible` | Telegram bot 的 PAT 缺写权限 | 补 `Actions: Read and write`，或将 bot 跑在已 `gh auth login` 的机器上 |
| `The path for one of the files in artifact is not valid` | hCaptcha 目录名含 `?` | 已在 `8c20b3f` 修复 |

---

## 六、本机网络：git TLS 中断

现象：

```
fatal: unable to access 'https://github.com/...':
TLS connect error: error:0A000126:SSL routines::unexpected eof while reading
```

`curl` 单次请求正常、`git push` 偶发失败，通常不是本机配置坏了，而是**网关做了透明代理**：

```bash
getent hosts github.com
# 198.18.0.49  github.com      ← 198.18.0.0/15 是 fake-ip 段
ip route get 198.18.0.49
# 198.18.0.49 via 10.0.0.1 dev enp3s0   ← 走路由器，不是直连
ping -c 8 198.18.0.49
# 100% packet loss            ← 正常，fake-ip 不回 ICMP
```

域名被解析到 fake-ip、流量经网关代理转出。curl 是一次性短连接所以察觉不到，git 的并发 + keep-alive 长连接更容易被中间设备提前 RST。

处置（本机侧能做的）：

```bash
bash scripts/fix-git-network.sh
```

脚本会设置：`http.version=HTTP/1.1`、`http.postBuffer=150MB`、`http.lowSpeedLimit/Time`、`http.maxRequests=1`、`core.compression=0`。

实测效果（同一网络下连续 10 次 `git ls-remote`）：

```
修复前：偶发 TLS EOF
修复后：ok=10 fail=0
```

仍然失败的话，说明网关代理本身不稳，可选：

```bash
# 换 SSH（22 端口不通时用 443）
git remote set-url origin git@github.com:<owner>/<repo>.git
# ~/.ssh/config 里加：
#   Host github.com
#     HostName ssh.github.com
#     Port 443
```

---

## 七、安全约定

- 凭据只放 GitHub Secrets，**不要写进仓库文件**、Issue 或提交信息
- 本地部署时 `bot/.env`、`bot/.accounts.json` 权限设为 `600`，且已被 `.gitignore` 排除
- 分享日志前先检查是否含邮箱、cookie、token
- 修改过 2FA 或密码后，Epic 会作废既有会话，属正常现象
