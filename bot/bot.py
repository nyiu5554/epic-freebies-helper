#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Epic 领取助手 · Telegram 指令机器人（纯标准库，零第三方依赖）

放在 Cloudflare Tunnel 后面，由 Telegram webhook 推送更新。
指令： /free /claim /status /cancel /help
"""
from __future__ import annotations

import html
import json
import os
import re
import subprocess
import time
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))


# ---------------------------------------------------------------- 配置
def load_env(path: str = os.path.join(ROOT, ".env")) -> None:
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            val = val.strip().strip("'\"")
            os.environ.setdefault(key, val)


load_env()

STATE_DIR = os.path.join(os.path.expanduser("~"), ".local", "state", "epic-bot")
LOG_PATH = os.getenv("BOT_LOG") or os.path.join(STATE_DIR, "bot.log")
OUTBOX = os.path.join(STATE_DIR, "outbox.jsonl")
OUTBOX_TTL = 6 * 3600
HEARTBEAT = os.path.join(STATE_DIR, "heartbeat")


def _touch_heartbeat() -> None:
    """供 systemd watchdog 判断进程是否还活着。"""
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(HEARTBEAT, "w", encoding="ascii") as fh:
            fh.write(str(int(time.time())))
    except OSError:
        pass

TG_TOKEN = os.getenv("TG_TOKEN", "")
TG_SECRET = os.getenv("TG_SECRET", "")
GH_TOKEN = os.getenv("GH_TOKEN", "")
ALLOWED_CHATS = {
    int(x) for x in re.split(r"[,\s]+", os.getenv("ALLOWED_CHAT_ID", "")) if x.strip().lstrip("-").isdigit()
}
REPO = os.getenv("GH_REPO", "nyiu5554/epic-freebies-helper")
WORKFLOW = os.getenv("GH_WORKFLOW", "epic-gamer.yml")
PORT = int(os.getenv("BOT_PORT", "8080"))
CLAIM_COOLDOWN = int(os.getenv("CLAIM_COOLDOWN", "60"))
# poll = 主动轮询（无需域名/隧道）；webhook = 被动接收（需要公网 HTTPS）
BOT_MODE = os.getenv("BOT_MODE", "poll").strip().lower()

_last_claim_ts = 0.0
_claim_lock = threading.Lock()


def log(*args, **kwargs) -> None:
    """带时间戳输出到 stdout 和 ~/.local/state/epic-bot/bot.log（>2MB 轮转）。"""
    msg = " ".join(str(a) for a in args)
    line = f"{datetime.now().astimezone().strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    print(line, flush=True)
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 2 * 1024 * 1024:
            os.replace(LOG_PATH, LOG_PATH + ".1")
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass

FREE_API_HOSTS = (
    "https://store-site-backend-static.ak.epicgames.com",
    "https://store-site-backend-static-ipv4.ak.epicgames.com",
)
FREE_API_PATH = "/freeGamesPromotions?locale=en-US&country=US&allowCountries=US"


# ---------------------------------------------------------------- HTTP 工具
def http_json(url: str, data: dict | None = None, headers: dict | None = None,
              timeout: int = 20, retries: int = 3):
    """GET/POST JSON。网络错误与 5xx/429 自动退避重试，其余 4xx 直接抛出。"""
    body = json.dumps(data).encode() if data is not None else None
    last: Exception | None = None
    for attempt in range(retries):
        req = urllib.request.Request(url, data=body, method="POST" if body else "GET")
        req.add_header("User-Agent", "epic-bot/1.0")
        if body:
            req.add_header("Content-Type", "application/json")
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
            return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as err:
            if err.code != 429 and 400 <= err.code < 500:
                raise
            last = err
        except Exception as err:  # noqa: BLE001
            last = err
        if attempt + 1 < retries:
            time.sleep(1.5 * (attempt + 1))
    raise last if last else RuntimeError("http_json failed")


def _tg_post(payload: dict, timeout: int = 20) -> dict:
    return http_json(
        f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage", payload, timeout=timeout
    )


def _outbox_push(payload: dict) -> None:
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(OUTBOX, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": time.time(), "payload": payload}, ensure_ascii=False) + "\n")
    except OSError as err:
        log(f"[warn] outbox write failed: {err}")


def _flush_outbox() -> None:
    """轮询正常时补发此前发送失败的回复；超过 6 小时的直接丢弃。"""
    if not os.path.exists(OUTBOX):
        return
    now = time.time()
    pending: list[dict] = []
    try:
        with open(OUTBOX, encoding="utf-8") as fh:
            for raw in fh:
                if not raw.strip():
                    continue
                item = json.loads(raw)
                if "payload" in item:
                    age = now - float(item.get("ts") or 0)
                    if age > OUTBOX_TTL:
                        log(f"[outbox] drop stale ({int(age // 60)}min): {str(item['payload'].get('text', ''))[:30]}")
                        continue
                    pending.append(item["payload"])
                else:  # 兼容旧格式
                    pending.append(item)
    except (OSError, ValueError):
        return
    if not pending:
        try:
            os.remove(OUTBOX)
        except OSError:
            pass
        return
    left: list[dict] = []
    sent = 0
    for payload in pending:
        try:
            _tg_post(payload)
            sent += 1
        except urllib.error.HTTPError as err:
            if err.code != 429 and 400 <= err.code < 500:
                log(f"[warn] outbox drop {err.code}: {str(payload.get('text', ''))[:40]}")
                continue
            left.append(payload)
        except Exception:  # noqa: BLE001
            left.append(payload)
    try:
        if left:
            tmp = OUTBOX + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.writelines(
                    json.dumps({"ts": now, "payload": p}, ensure_ascii=False) + "\n"
                    for p in left
                )
            os.replace(tmp, OUTBOX)
        else:
            os.remove(OUTBOX)
        dropped = len(pending) - len(left) - sent
        if sent or dropped:
            log(f"[outbox] sent {sent}, dropped {dropped}, left {len(left)}")
    except OSError as err:
        log(f"[warn] outbox rewrite failed: {err}")


def _plain(text: str) -> str:
    """去掉 HTML 标签与实体，用于 parse_mode 失败后的降级重发。"""
    text = re.sub(r"<[^>]*>", "", text)
    return (text.replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"')
                .replace("&#39;", "'").replace("&amp;", "&"))


def tg_send(chat_id: int, text: str, reply_to: int | None = None) -> None:
    payload = {
        "chat_id": chat_id,
        "text": text[:4000],
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_to:
        payload["reply_to_message_id"] = reply_to
    try:
        _tg_post(payload)
    except urllib.error.HTTPError as err:
        if err.code == 400:
            # HTML 实体不合法时降级成纯文本重发一次
            payload.pop("parse_mode", None)
            payload["text"] = _plain(text)[:4000]
            try:
                _tg_post(payload)
            except Exception as err2:  # noqa: BLE001
                log(f"[warn] tg_send failed (html+plain): {err2}")
                return
        elif err.code != 429 and 400 <= err.code < 500:
            log(f"[warn] tg_send rejected {err.code}: {err}")
            return
        else:
            log(f"[warn] tg_send failed ({err}); queued for retry")
            _outbox_push(payload)
            return
    except Exception as err:  # noqa: BLE001
        log(f"[warn] tg_send failed ({err}); queued for retry")
        _outbox_push(payload)
        return
    log(f"[send] chat_id={chat_id} {_plain(text)[:50]}")


def _gh_cli_api(method: str, path: str, payload: dict | None = None):
    """退回本机 gh 登录态（keyring）调用 API。fine-grained PAT 缺权限时用。"""
    env = dict(os.environ)
    env.pop("GH_TOKEN", None)
    env.pop("GITHUB_TOKEN", None)
    args = ["gh", "api", "-X", method, path]
    if payload is not None:
        args += ["--input", "-"]
    proc = subprocess.run(
        args,
        input=json.dumps(payload) if payload is not None else None,
        text=True,
        capture_output=True,
        env=env,
        timeout=60,
    )
    if proc.returncode != 0:
        out = (proc.stderr or proc.stdout).strip().splitlines()
        raise RuntimeError(out[-1][:250] if out else f"gh api exit {proc.returncode}")
    return json.loads(proc.stdout) if proc.stdout.strip() else {}


def gh_api(method: str, path: str, payload: dict | None = None):
    try:
        return http_json(
            f"https://api.github.com{path}",
            payload,
            headers={
                "Authorization": f"Bearer {GH_TOKEN}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
    except urllib.error.HTTPError as err:
        if err.code not in (401, 403):
            raise
        log(f"[gh] PAT 无权 {method} {path} ({err.code})，改用本机 gh 登录态", flush=True)
        return _gh_cli_api(method, path, payload)


# ---------------------------------------------------------------- 免费游戏查询
def _dt(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _local(value: datetime) -> str:
    return value.astimezone().strftime("%m-%d %H:%M")


def fetch_free_games() -> tuple[list[dict], list[dict]]:
    """返回 (当前免费, 即将免费)。匿名请求，不需要登录。"""
    last_err = None
    data = None
    for host in FREE_API_HOSTS:
        try:
            data = http_json(host + FREE_API_PATH)
            break
        except Exception as err:  # noqa: BLE001
            last_err = err
    if data is None:
        raise RuntimeError(f"Epic 接口不可用: {last_err}")

    now = datetime.now(timezone.utc)
    current: list[dict] = []
    upcoming: list[dict] = []
    for item in data["data"]["Catalog"]["searchStore"]["elements"]:
        promos = item.get("promotions") or {}
        for group, bucket in (
            ("promotionalOffers", current),
            ("upcomingPromotionalOffers", upcoming),
        ):
            for offer in promos.get(group) or []:
                for promo in offer.get("promotionalOffers", []):
                    if promo["discountSetting"]["discountPercentage"] != 0:
                        continue
                    start, end = _dt(promo["startDate"]), _dt(promo["endDate"])
                    if start <= now < end:
                        bucket.append({"title": item.get("title"), "start": start, "end": end})
                    elif start > now:
                        bucket.append({"title": item.get("title"), "start": start, "end": end})
    return current, upcoming


def format_free_games() -> str:
    current, upcoming = fetch_free_games()
    lines = ["🎮 <b>Epic 免费游戏</b>", ""]
    if current:
        lines.append(f"<b>本期可领</b>（{len(current)} 款）")
        for g in current:
            lines.append(f"• {g['title']}  —  截止 {_local(g['end'])}")
    else:
        lines.append("本期暂无可领游戏")
    if upcoming:
        lines.append("")
        lines.append("<b>即将开始</b>")
        for g in sorted(upcoming, key=lambda x: x["start"])[:8]:
            lines.append(f"• {g['title']}  —  {_local(g['start'])} 开始")
    lines.append("")
    lines.append('🔗 <a href="https://store.epicgames.com/en-US/free-games">商店页面</a>')
    return "\n".join(lines)


# ---------------------------------------------------------------- 指令实现
def cmd_free(chat_id: int, msg_id: int, arg: str = "") -> None:
    try:
        tg_send(chat_id, format_free_games(), msg_id)
    except Exception as err:  # noqa: BLE001
        tg_send(chat_id, f"❌ 查询失败\n<code>{html.escape(str(err))}</code>", msg_id)


def cmd_claim(chat_id: int, msg_id: int, arg: str = "") -> None:
    global _last_claim_ts
    force = arg.strip().lower() in ("force", "强制", "重跑")
    if not force:
        try:
            skip_reason = _claim_precheck()
        except Exception as err:  # noqa: BLE001
            # fail-open：判断不出来就照常跑，绝不因为检查出错而漏领
            log(f"[claim] precheck fail-open: {type(err).__name__}: {err}", flush=True)
            skip_reason = None
        if skip_reason:
            tg_send(chat_id, skip_reason, msg_id)
            return
    with _claim_lock:
        left = CLAIM_COOLDOWN - (time.time() - _last_claim_ts)
        if left > 0:
            tg_send(chat_id, f"⏳ 冷却中，还要等 {int(left) + 1} 秒", msg_id)
            return
        _last_claim_ts = time.time()
    try:
        gh_api("POST", f"/repos/{REPO}/actions/workflows/{WORKFLOW}/dispatches", {"ref": "master"})
        tg_send(
            chat_id,
            "🚀 已触发领取任务\n结果会在跑完后自动推送到这里（约 15–20 分钟）",
            msg_id,
        )
    except Exception as err:  # noqa: BLE001
        tg_send(chat_id, f"❌ 触发失败\n<code>{html.escape(str(err))}</code>", msg_id)


def _latest_run() -> dict:
    data = gh_api("GET", f"/repos/{REPO}/actions/runs?per_page=1")
    runs = data.get("workflow_runs") or []
    if not runs:
        raise RuntimeError("没有任何运行记录")
    return runs[0]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """GitHub 日志接口先 302 到 Azure Blob，带着 Authorization 跟过去会被拒。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_LOG_TS = re.compile(r"^\d{4}-\d{2}-\d{2}T[\d:.]+Z\s?")


def fetch_run_log(run_id: int) -> str:
    jobs = gh_api("GET", f"/repos/{REPO}/actions/runs/{run_id}/jobs").get("jobs") or []
    if not jobs:
        raise RuntimeError("这次运行没有 job 记录")
    job = next((j for j in jobs if j.get("name") == "epic-gamer"), jobs[0])
    if job.get("status") != "completed":
        raise RuntimeError(f"任务还在 {job.get('status')}，日志要等结束后才能下载")

    url = f"https://api.github.com/repos/{REPO}/actions/jobs/{job['id']}/logs"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {GH_TOKEN}"})
    try:
        urllib.request.build_opener(_NoRedirect).open(req, timeout=30)
        raise RuntimeError("GitHub 未返回日志重定向")
    except urllib.error.HTTPError as err:
        if err.code != 302:
            raise RuntimeError(f"GitHub 返回 {err.code}") from err
        location = err.headers.get("Location")
        if not location:
            raise RuntimeError("GitHub 未返回日志地址")
    with urllib.request.urlopen(location, timeout=60) as resp:  # 不带 Authorization
        raw = resp.read().decode("utf-8", "replace")
    return raw.lstrip("\ufeff")


def _claim_precheck() -> str | None:
    """返回跳过原因；返回 None 表示应当照常触发。"""
    runs = gh_api("GET", f"/repos/{REPO}/actions/runs?per_page=3").get("workflow_runs") or []
    for run in runs:
        if run.get("status") in ("in_progress", "queued"):
            return (
                f"⏳ 已有任务在跑（#{run['run_number']}，{run['status']}）\n"
                f'跑完会自动推送结果：<a href="{run["html_url"]}">查看</a>'
            )

    current, _ = fetch_free_games()
    if not current:
        return "📭 本周没有可领取的免费游戏"
    if not runs:
        return None

    run = runs[0]
    if run.get("conclusion") != "success":
        return None
    created = _dt(run["created_at"])
    newest_start = max(game["start"] for game in current)
    if created < newest_start:
        return None  # 上次成功跑在本批游戏上架之前，说明还没领过
    log = fetch_run_log(run["id"]).lower()
    if "already in library" not in log and "confirmed" not in log:
        return None

    titles = "、".join(game["title"] for game in current)
    deadline = min(game["end"] for game in current)
    return (
        f"✅ 本周已经领过了\n\n🎮 {titles}\n"
        f"上次成功：#{run['run_number']}（{_local(created)}）\n"
        f"本批截止：{_local(deadline)}\n\n"
        "确实要重跑就发 <code>/claim force</code>"
    )


RAW_LEDGER_URL = f"https://raw.githubusercontent.com/{REPO}/master/claimed-games.txt"


def cmd_claimed(chat_id: int, msg_id: int, arg: str = "") -> None:
    """查看 claimed-games.txt 台账，可按关键词过滤。"""
    try:
        req = urllib.request.Request(RAW_LEDGER_URL, headers={"User-Agent": "epic-bot/1.0"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            text = resp.read().decode("utf-8", "replace")
    except Exception as err:  # noqa: BLE001
        tg_send(chat_id, f"❌ 台账读取失败\n<code>{html.escape(str(err))}</code>", msg_id)
        return

    rows = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]
    q = arg.strip()
    if q:
        rows = [r for r in rows if q.lower() in r.lower()]
    if not rows:
        suffix = f"（过滤：<code>{html.escape(q)}</code>）" if q else ""
        tg_send(chat_id, f"📭 台账里还没有记录{suffix}", msg_id)
        return

    shown = rows[-40:]
    body = "\n".join(html.escape(r) for r in shown)
    if len(body) > 3300:
        body = "…（已截断）\n" + body[-3300:]
    head = f"🗂 <b>已领取台账</b>（共 {len(rows)} 条，显示最近 {len(shown)}）"
    tg_send(chat_id, f"{head}\n<pre>{body}</pre>", msg_id)


RAW_ACCOUNTS_URL = f"https://raw.githubusercontent.com/{REPO}/master/claimed-accounts.txt"


def _aggregate_accounts(rows: list[str]) -> list[str]:
    """从明细台账现场汇总（汇总文件缺失时的兜底）。"""
    groups: dict[str, dict] = {}
    order: list[str] = []
    for row in rows:
        parts = [p.strip() for p in row.split("|")]
        if len(parts) < 4:
            continue
        date, account, game, status = parts[0], parts[1], parts[2], parts[3]
        group = groups.get(account)
        if group is None:
            group = {"total": 0, "claimed": 0, "owned": 0, "last": "", "games": []}
            groups[account] = group
            order.append(account)
        group["total"] += 1
        if status == "已领取":
            group["claimed"] += 1
        else:
            group["owned"] += 1
        group["last"] = max(group["last"], date)
        if game and game not in group["games"]:
            group["games"].append(game)
    return [
        f"{account} | {g['total']} | {g['claimed']} | {g['owned']} | {g['last']} | "
        + "; ".join(g["games"][:8])
        + (" …" if len(g["games"]) > 8 else "")
        for account in order
        for g in (groups[account],)
    ]


def _fetch_text(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "epic-bot/1.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.read().decode("utf-8", "replace")


def cmd_accounts(chat_id: int, msg_id: int, arg: str = "") -> None:
    """按账号汇总：每个账号领了几款、最近一次、游戏名。"""
    try:
        try:
            text = _fetch_text(RAW_ACCOUNTS_URL)
            rows = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]
        except Exception:
            detail = _fetch_text(RAW_LEDGER_URL)
            rows = _aggregate_accounts(
                [ln.strip() for ln in detail.splitlines() if ln.strip() and not ln.startswith("#")]
            )
    except Exception as err:  # noqa: BLE001
        tg_send(chat_id, f"❌ 汇总读取失败\n<code>{html.escape(str(err))}</code>", msg_id)
        return

    if not rows:
        tg_send(chat_id, "📭 还没有账号领取记录", msg_id)
        return
    body = "\n".join(html.escape(r) for r in rows)
    if len(body) > 3300:
        body = "…（已截断）\n" + body[-3300:]
    tg_send(chat_id, f"👥 <b>账号领取汇总</b>（{len(rows)} 个账号）\n<pre>{body}</pre>", msg_id)


def cmd_logs(chat_id: int, msg_id: int, arg: str = "") -> None:
    try:
        run = _latest_run()
        text = fetch_run_log(run["id"])
    except Exception as err:  # noqa: BLE001
        tg_send(chat_id, f"❌ 日志获取失败\n<code>{html.escape(str(err))}</code>", msg_id)
        return

    lines = [_LOG_TS.sub("", _ANSI.sub("", ln)).rstrip() for ln in text.splitlines()]
    lines = [ln for ln in lines if ln.strip()]
    only_err = arg.strip().lower() in ("err", "error", "错误", "日志错误")
    if only_err:
        picked = [ln for ln in lines if "| ERROR" in ln or "| WARNING" in ln]
        if not picked:
            picked = ["（没有 ERROR / WARNING）"]
        head = f"🚨 <b>#{run['run_number']} 最近的错误</b>\n"
    else:
        picked = lines[-60:]
        head = f"📜 <b>#{run['run_number']} 日志尾部</b>\n"
    body = "\n".join(picked)
    if len(body) > 3200:
        body = "…（已截断）\n" + body[-3200:]
    tg_send(chat_id, f"{head}<pre>{body}</pre>", msg_id)


def cmd_status(chat_id: int, msg_id: int, arg: str = "") -> None:
    try:
        run = _latest_run()
        icon = {"success": "✅", "failure": "❌", "cancelled": "⛔"}.get(run.get("conclusion"), "⏳")
        created = _dt(run["created_at"])
        text = (
            f"{icon} <b>#{run['run_number']}</b>  {run['status']}"
            f" / {run.get('conclusion') or '进行中'}\n"
            f"触发方式：{run['event']}\n"
            f"开始：{_local(created)}\n"
            f'<a href="{run["html_url"]}">在 GitHub 查看</a>'
        )
        tg_send(chat_id, text, msg_id)
    except Exception as err:  # noqa: BLE001
        tg_send(chat_id, f"❌ 查询失败\n<code>{html.escape(str(err))}</code>", msg_id)


def cmd_cancel(chat_id: int, msg_id: int, arg: str = "") -> None:
    try:
        runs = gh_api("GET", f"/repos/{REPO}/actions/runs?per_page=5").get("workflow_runs") or []
        running = [r for r in runs if r["status"] in ("in_progress", "queued")]
        if not running:
            tg_send(chat_id, "没有正在运行的任务", msg_id)
            return
        run = running[0]
        gh_api("POST", f"/repos/{REPO}/actions/runs/{run['id']}/cancel")
        tg_send(chat_id, f"⛔ 已请求取消 #{run['run_number']}", msg_id)
    except Exception as err:  # noqa: BLE001
        tg_send(chat_id, f"❌ 取消失败\n<code>{html.escape(str(err))}</code>", msg_id)


HELP_TEXT = (
    "🤖 <b>Epic 领取助手</b>\n\n"
    "/free — 查本周免费游戏（不登录，零风险）\n"
    "/claimed — 查看已领取台账（/claimed 关键词 可过滤）\n"
    "/accounts — 按账号汇总（哪个账号领了哪些）\n"
    "/claim — 触发领取（已领过会自动跳过）\n"
    "/claim force — 强制重跑\n"
    "/status — 查看最近一次运行状态\n"
    "/logs — 最近一次运行的日志尾部\n"
    "/logs err — 只看 ERROR / WARNING\n"
    "/cancel — 取消正在运行的任务\n"
    "/account — 查看账号列表\n"
    "/account add 邮箱 密码 — 增加一个账号\n"
    "/account del 序号 — 删除一个账号\n"
    "/account set 邮箱 密码 — 只保留这一个\n"
    "/help — 显示这条帮助\n\n"
    "中文别名同样可用：/领取 /状态 /日志 /取消 /免费 /已领 /账户 /账号"
)

ACCOUNTS_FILE = os.path.join(ROOT, ".accounts.json")
LEGACY_ACCOUNT_FILE = os.path.join(ROOT, ".account.json")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _load_accounts() -> list[dict]:
    try:
        with open(ACCOUNTS_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        items = data.get("accounts")
        if isinstance(items, list):
            return [a for a in items if a.get("email")]
    except FileNotFoundError:
        pass
    except Exception:  # noqa: BLE001
        pass
    try:  # 迁移旧的单账号记录（只有邮箱）
        with open(LEGACY_ACCOUNT_FILE, encoding="utf-8") as fh:
            old = json.load(fh)
        if old.get("email"):
            return [{"email": old["email"], "password": ""}]
    except Exception:  # noqa: BLE001
        pass
    return []


def _save_accounts(items: list[dict]) -> None:
    with open(ACCOUNTS_FILE, "w", encoding="utf-8") as fh:
        json.dump({"accounts": items}, fh, ensure_ascii=False, indent=2)
    os.chmod(ACCOUNTS_FILE, 0o600)


def _mask_email(email: str) -> str:
    name, _, domain = email.partition("@")
    if not domain:
        return "未设置"
    return f"{name[:2]}{'*' * max(len(name) - 2, 1)}@{domain}"


def _mask_secret(value: str) -> str:
    return f"{value[:3]}…{value[-2:]}" if len(value) > 6 else "***"


def _gh_run(args: list[str], value: str | None = None) -> None:
    env = dict(os.environ)
    env.pop("GH_TOKEN", None)
    env.pop("GITHUB_TOKEN", None)
    proc = subprocess.run(
        ["gh", *args], input=value, text=True, capture_output=True, env=env, timeout=30
    )
    if proc.returncode != 0:
        out = (proc.stderr or proc.stdout).strip().splitlines()
        raise RuntimeError(out[-1][:200] if out else f"gh exit {proc.returncode}")


def _gh_secret_set(name: str, value: str) -> None:
    """写仓库 Secret：先用 bot 的 PAT；403 时退回本机 gh 登录态（keyring）。"""
    last = ""
    for use_pat in (True, False):
        env = dict(os.environ)
        env.pop("GITHUB_TOKEN", None)
        if use_pat:
            env["GH_TOKEN"] = GH_TOKEN
        else:
            env.pop("GH_TOKEN", None)
        proc = subprocess.run(
            ["gh", "secret", "set", name, "-R", REPO],
            input=value, text=True, capture_output=True, env=env, timeout=30,
        )
        if proc.returncode == 0:
            return
        out = (proc.stderr or proc.stdout).strip().splitlines()
        last = out[-1][:200] if out else f"exit {proc.returncode}"
    raise RuntimeError(f"{name} 写入失败：{last}")


def _sync_to_github(items: list[dict]) -> list[str]:
    """把本地账号列表同步成 EPIC_ACCOUNTS（+ 首个账号的单账号兼容配置）。"""
    ready = [a for a in items if a.get("email") and a.get("password")]
    if not ready:
        raise RuntimeError("没有带密码的账号，无法同步")
    lines = "\n".join(f"{a['email']}:{a['password']}" for a in ready)
    _gh_secret_set("EPIC_ACCOUNTS", lines)
    _gh_secret_set("EPIC_EMAIL", ready[0]["email"])
    _gh_secret_set("EPIC_PASSWORD", ready[0]["password"])
    timeout = max(60, 30 * len(ready))
    _gh_run(["variable", "set", "JOB_TIMEOUT_MINUTES", "-R", REPO, "-b", str(timeout)])
    notes = []
    if len(ready) != len(items):
        skipped = [a["email"] for a in items if not a.get("password")]
        notes.append(f"⚠️ 以下账号缺密码，未写入：{', '.join(skipped)}")
    return notes


def tg_delete(chat_id: int, msg_id: int) -> bool:
    try:
        http_json(
            f"https://api.telegram.org/bot{TG_TOKEN}/deleteMessage",
            {"chat_id": chat_id, "message_id": msg_id},
        )
        return True
    except Exception:  # noqa: BLE001
        return False


def _account_list_text(items: list[dict]) -> str:
    if not items:
        return "👤 <b>Epic 账号</b>\n还没有配置账号\n\n添加：<code>/account add 邮箱 密码</code>"
    lines = [f"👤 <b>Epic 账号</b>（{len(items)}）"]
    for idx, acc in enumerate(items, 1):
        flag = "" if acc.get("password") else "  ⚠️ 缺密码"
        lines.append(f"{idx}. <code>{_mask_email(acc['email'])}</code>{flag}")
    lines += [
        "",
        "多账号会在同一次运行里<b>串行</b>执行，耗时叠加，超时已自动调大。",
        "",
        "添加：<code>/account add 邮箱 密码</code>",
        "删除：<code>/account del 序号或邮箱</code>",
        "替换全部：<code>/account set 邮箱 密码</code>",
    ]
    return "\n".join(lines)


def cmd_account(chat_id: int, msg_id: int, arg: str = "") -> None:
    parts = arg.split(maxsplit=2)
    sub = parts[0].lower() if parts else ""
    items = _load_accounts()

    if sub in ("add", "添加", "新增", "增加"):
        if len(parts) < 3:
            tg_send(chat_id, "格式：<code>/account add 邮箱 密码</code>", msg_id)
            return
        email, password = parts[1].strip(), parts[2].strip()
        if not EMAIL_RE.match(email):
            tg_send(chat_id, "❌ 邮箱格式不对", msg_id)
            return
        if len(password) < 6:
            tg_send(chat_id, "❌ 密码太短（至少 6 位）", msg_id)
            return
        items = [a for a in items if a["email"].lower() != email.lower()]
        items.append({"email": email, "password": password})
        action = "添加"
    elif sub in ("set", "设置", "設定"):
        if len(parts) < 3:
            tg_send(chat_id, "格式：<code>/account set 邮箱 密码</code>", msg_id)
            return
        email, password = parts[1].strip(), parts[2].strip()
        if not EMAIL_RE.match(email):
            tg_send(chat_id, "❌ 邮箱格式不对", msg_id)
            return
        if len(password) < 6:
            tg_send(chat_id, "❌ 密码太短（至少 6 位）", msg_id)
            return
        items = [{"email": email, "password": password}]
        action = "替换"
    elif sub in ("del", "delete", "remove", "删除", "移除"):
        if len(parts) < 2:
            tg_send(chat_id, "格式：<code>/account del 序号或邮箱</code>", msg_id)
            return
        target = parts[1].strip()
        if target.isdigit():
            idx = int(target) - 1
            if not 0 <= idx < len(items):
                tg_send(chat_id, "❌ 没有这个序号", msg_id)
                return
            removed = items.pop(idx)
        else:
            before = len(items)
            items = [a for a in items if a["email"].lower() != target.lower()]
            removed = {"email": target} if len(items) < before else None
            if not removed:
                tg_send(chat_id, "❌ 没有这个账号", msg_id)
                return
        if not items:
            _save_accounts(items)
            tg_send(chat_id, f"🗑 已删除 <code>{_mask_email(removed['email'])}</code>\n账号列表已空，下次请用 /account add", msg_id)
            return
        action = "删除"
    else:
        tg_send(chat_id, _account_list_text(items), msg_id)
        return

    _save_accounts(items)
    try:
        notes = _sync_to_github(items)
    except Exception as err:  # noqa: BLE001
        tg_send(chat_id, f"⚠️ 已{action}到本地，但同步 GitHub 失败\n<code>{html.escape(str(err))}</code>", msg_id)
        return
    deleted = tg_delete(chat_id, msg_id)
    note = "" if deleted else "\n⚠️ 请手动删除上面那条含密码的消息"
    body = f"✅ 已{action}，当前 {len([a for a in items if a.get('password')])} 个可用账号\n" + "\n".join(notes)
    tg_send(chat_id, body + note, None)
    tg_send(chat_id, _account_list_text(_load_accounts()), None)


ALIASES = {
    "/claim": cmd_claim, "/领取": cmd_claim,
    "/free": cmd_free, "/免费": cmd_free,
    "/claimed": cmd_claimed, "/已领": cmd_claimed, "/已領": cmd_claimed, "/台账": cmd_claimed,
    "/accounts": cmd_accounts, "/账户": cmd_accounts, "/賬戶": cmd_accounts, "/账号领取": cmd_accounts,
    "/status": cmd_status, "/状态": cmd_status,
    "/logs": cmd_logs, "/日志": cmd_logs,
    "/cancel": cmd_cancel, "/取消": cmd_cancel,
    "/account": cmd_account, "/账号": cmd_account, "/帳號": cmd_account,
}


def dispatch_command(chat_id: int, msg_id: int, text: str) -> None:
    cmd, _, rest = text.strip().partition(" ")
    cmd = cmd.split("@")[0].lower()
    handler = ALIASES.get(cmd)
    if handler:
        threading.Thread(
            target=handler, args=(chat_id, msg_id, rest.strip()), daemon=True
        ).start()
    else:
        tg_send(chat_id, HELP_TEXT, msg_id)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 静音默认访问日志
        log(f"[http] {self.address_string()} {fmt % args}", flush=True)

    def _reply(self, code: int, body: bytes = b"ok") -> None:
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        self._reply(200, b"epic-bot alive")

    def do_POST(self):  # noqa: N802
        if not self.path.startswith("/tg"):
            self._reply(404, b"not found")
            return
        if TG_SECRET and self.headers.get("X-Telegram-Bot-Api-Secret-Token") != TG_SECRET:
            self._reply(403, b"forbidden")
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            update = json.loads(self.rfile.read(length) or b"{}")
        except Exception:  # noqa: BLE001
            self._reply(400, b"bad request")
            return

        self._reply(200)  # 先回 200，Telegram 才不会重推
        _handle_update(update)


def _handle_update(update: dict) -> None:
    message = update.get("message") or update.get("edited_message") or {}
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    text = (message.get("text") or "").strip()
    # 中文输入法常打出全角斜杠 / 全角空格，统一归一化，否则会静默丢弃
    if text[:1] in ("／", "∕", "⁄"):
        text = "/" + text[1:]
    if not chat_id or not text.startswith("/"):
        return
    head = text.split()[0][:40]
    body = "" if head.lower() in ("/account", "/账号", "/帳號", "/account@epic_news_sign_auto_bot") else text[:120]
    if ALLOWED_CHATS and chat_id not in ALLOWED_CHATS:
        log(f"[deny] chat_id={chat_id} cmd={head}")
        return
    log(f"[cmd] chat_id={chat_id} {head}{(' | ' + body) if body else ''}")
    dispatch_command(chat_id, message.get("message_id"), text)


def _run_handler(update: dict) -> None:
    try:
        _handle_update(update)
    except Exception as err:  # noqa: BLE001
        log(f"[handler] {type(err).__name__}: {err}")


def poll_forever() -> None:
    """long polling：不需要公网地址、不需要隧道、不需要域名。"""
    while True:
        try:
            http_json(f"https://api.telegram.org/bot{TG_TOKEN}/deleteWebhook", {"drop_pending_updates": False})
            me = http_json(f"https://api.telegram.org/bot{TG_TOKEN}/getMe")["result"]
            break
        except Exception as err:  # noqa: BLE001
            log(f"[startup] 连接 Telegram 失败（{err}），10s 后重试")
            time.sleep(10)
    log(f"polling as @{me.get('username')} (long polling, no tunnel needed)")

    offset = 0
    while True:
        try:
            url = (
                f"https://api.telegram.org/bot{TG_TOKEN}/getUpdates"
                f"?timeout=50&offset={offset}&allowed_updates=%5B%22message%22%5D"
            )
            data = http_json(url, timeout=70, retries=2)
        except urllib.error.HTTPError as err:
            if err.code == 409:
                log("[poll] 409 另一个 poller 在抢通道，5s 后重试")
            else:
                log(f"[poll] error: {err}; retry in 5s")
            time.sleep(5)
            continue
        except Exception as err:  # noqa: BLE001
            log(f"[poll] error: {err}; retry in 5s")
            time.sleep(5)
            continue
        _flush_outbox()
        _touch_heartbeat()
        for update in data.get("result") or []:
            offset = update["update_id"] + 1
            threading.Thread(target=_run_handler, args=(update,), daemon=True).start()


def main() -> None:
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
    except OSError:
        pass
    log(f"启动：日志写入 {LOG_PATH}")
    _touch_heartbeat()
    if not TG_TOKEN:
        raise SystemExit("缺少 TG_TOKEN（见 .env.example）")
    if not GH_TOKEN:
        log("[warn] GH_TOKEN 为空：/claim /status /cancel 会失败，/free 仍可用", flush=True)
    if not ALLOWED_CHATS:
        log("[warn] ALLOWED_CHAT_ID 为空，任何人都能控制这个 bot", flush=True)

    if BOT_MODE == "webhook":
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
        log(f"webhook mode, listening on 127.0.0.1:{PORT}", flush=True)
        server.serve_forever()
    else:
        poll_forever()


if __name__ == "__main__":
    main()
