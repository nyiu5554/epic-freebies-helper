/**
 * Epic 领取助手 · Cloudflare Worker 版
 *
 * 指令：/free /claimed /claim /status /logs /cancel /help
 * 入口：POST /tg（Telegram webhook，需 X-Telegram-Bot-Api-Secret-Token）
 * 定时：Worker Cron 精确触发 GitHub Actions（比 GitHub cron 稳）
 */

export interface Env {
  TG_TOKEN: string;
  TG_SECRET: string;
  GH_TOKEN: string;
  BOT_KV: KVNamespace;
  GH_REPO?: string;
  GH_WORKFLOW?: string;
  ALLOWED_CHAT_ID?: string;
}

type TelegramMessage = {
  message_id: number;
  chat: { id: number };
  text?: string;
};

type TelegramUpdate = {
  update_id: number;
  message?: TelegramMessage;
  edited_message?: TelegramMessage;
};

type Game = { title: string; start: number; end: number };

type Command = (env: Env, chatId: number, msgId: number, arg: string) => Promise<void>;

const FREE_HOSTS = [
  "https://store-site-backend-static.ak.epicgames.com",
  "https://store-site-backend-static-ipv4.ak.epicgames.com",
];
const FREE_PATH = "/freeGamesPromotions?locale=en-US&country=US&allowCountries=US";
const COOLDOWN = 60;
const HOLIDAY_START = 1210;
const HOLIDAY_END = 110;

// ---------------------------------------------------------------- 基础工具

function repo(env: Env): string {
  return env.GH_REPO || "nyiu5554/epic-freebies-helper";
}

function workflow(env: Env): string {
  return env.GH_WORKFLOW || "epic-gamer.yml";
}

function esc(value: unknown): string {
  return String(value)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
}

function plain(text: string): string {
  return text
    .replace(/<[^>]*>/g, "")
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'")
    .replace(/&amp;/g, "&");
}

function allowedChats(env: Env): Set<number> {
  return new Set(
    (env.ALLOWED_CHAT_ID || "")
      .split(/[,\s]+/)
      .filter((x) => x.trim())
      .map((x) => Number(x))
      .filter((x) => Number.isFinite(x)),
  );
}

function localTime(ms: number): string {
  // Worker 时区固定 UTC，手工转成 Asia/Shanghai (UTC+8)
  const d = new Date(ms + 8 * 3600 * 1000);
  const mm = String(d.getUTCMonth() + 1).padStart(2, "0");
  const dd = String(d.getUTCDate()).padStart(2, "0");
  const hh = String(d.getUTCHours()).padStart(2, "0");
  const mi = String(d.getUTCMinutes()).padStart(2, "0");
  return `${mm}-${dd} ${hh}:${mi}`;
}

// ---------------------------------------------------------------- Telegram

async function tgApi(env: Env, method: string, payload: unknown): Promise<{ ok: boolean; status: number; data: any }> {
  const res = await fetch(`https://api.telegram.org/bot${env.TG_TOKEN}/${method}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
    signal: AbortSignal.timeout(15000),
  });
  const data: any = await res.json().catch(() => ({}));
  return { ok: res.ok && data?.ok !== false, status: res.status, data };
}

async function tgSend(env: Env, chatId: number, text: string, replyTo?: number): Promise<void> {
  const payload: Record<string, unknown> = {
    chat_id: chatId,
    text: text.slice(0, 4000),
    parse_mode: "HTML",
    disable_web_page_preview: true,
  };
  if (replyTo) payload.reply_to_message_id = replyTo;

  let result = await tgApi(env, "sendMessage", payload);
  if (!result.ok && result.status === 400) {
    // HTML 实体不合法时降级为纯文本
    delete payload.parse_mode;
    payload.text = plain(text).slice(0, 4000);
    result = await tgApi(env, "sendMessage", payload);
  }
  if (!result.ok) {
    console.error("tgSend failed", result.status, JSON.stringify(result.data).slice(0, 200));
  }
}

// ---------------------------------------------------------------- GitHub

async function gh(env: Env, method: string, path: string, body?: unknown): Promise<any> {
  const res = await fetch(`https://api.github.com${path}`, {
    method,
    headers: {
      Authorization: `Bearer ${env.GH_TOKEN}`,
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "epic-bot-worker/1.0",
    },
    body: body === undefined ? undefined : JSON.stringify(body),
    signal: AbortSignal.timeout(25000),
  });
  if (!res.ok) {
    const detail = await res.text().catch(() => "");
    throw new Error(`${res.status} ${detail}`.slice(0, 240));
  }
  if (res.status === 204) return null;
  return res.json();
}

// ---------------------------------------------------------------- Epic 数据

async function fetchFreeGames(): Promise<{ current: Game[]; upcoming: Game[] }> {
  let lastError: unknown = null;
  let data: any = null;
  for (const host of FREE_HOSTS) {
    try {
      const res = await fetch(host + FREE_PATH, {
        headers: { "User-Agent": "epic-bot-worker/1.0" },
        signal: AbortSignal.timeout(20000),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      data = await res.json();
      break;
    } catch (err) {
      lastError = err;
    }
  }
  if (!data) throw new Error(`Epic 接口不可用: ${lastError}`);

  const now = Date.now();
  const current: Game[] = [];
  const upcoming: Game[] = [];
  const elements = data?.data?.Catalog?.searchStore?.elements ?? [];
  for (const item of elements) {
    const promos = item?.promotions ?? {};
    for (const [group, bucket] of [
      ["promotionalOffers", current],
      ["upcomingPromotionalOffers", upcoming],
    ] as const) {
      for (const offer of promos[group] ?? []) {
        for (const promo of offer?.promotionalOffers ?? []) {
          if (promo?.discountSetting?.discountPercentage !== 0) continue;
          const start = Date.parse(promo.startDate);
          const end = Date.parse(promo.endDate);
          if (!Number.isFinite(start) || !Number.isFinite(end)) continue;
          if (start <= now && now < end) {
            bucket.push({ title: item.title, start, end });
          } else if (start > now) {
            bucket.push({ title: item.title, start, end });
          }
        }
      }
    }
  }
  return { current, upcoming };
}

function formatFreeGames(current: Game[], upcoming: Game[]): string {
  const lines = ["🎮 <b>Epic 免费游戏</b>", ""];
  if (current.length) {
    lines.push(`<b>本期可领</b>（${current.length} 款）`);
    for (const g of current) lines.push(`• ${esc(g.title)}  —  截止 ${localTime(g.end)}`);
  } else {
    lines.push("本期暂无可领游戏");
  }
  if (upcoming.length) {
    lines.push("", "<b>即将开始</b>");
    for (const g of upcoming.sort((a, b) => a.start - b.start).slice(0, 8)) {
      lines.push(`• ${esc(g.title)}  —  ${localTime(g.start)} 开始`);
    }
  }
  lines.push("", '🔗 <a href="https://store.epicgames.com/en-US/free-games">商店页面</a>');
  return lines.join("\n");
}

// ---------------------------------------------------------------- 指令实现

const cmdFree: Command = async (env, chatId, msgId) => {
  try {
    const { current, upcoming } = await fetchFreeGames();
    await tgSend(env, chatId, formatFreeGames(current, upcoming), msgId);
  } catch (err) {
    await tgSend(env, chatId, `❌ 查询失败\n<code>${esc(err)}</code>`, msgId);
  }
};

const cmdClaimed: Command = async (env, chatId, msgId, arg) => {
  try {
    const url = `https://raw.githubusercontent.com/${repo(env)}/master/claimed-games.txt`;
    const res = await fetch(`${url}?t=${Math.floor(Date.now() / 60000)}`, {
      headers: { "User-Agent": "epic-bot-worker/1.0" },
      signal: AbortSignal.timeout(20000),
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const text = await res.text();
    let rows = text
      .split("\n")
      .map((x) => x.trim())
      .filter((x) => x && !x.startsWith("#"));
    const q = arg.trim();
    if (q) rows = rows.filter((r) => r.toLowerCase().includes(q.toLowerCase()));
    if (!rows.length) {
      await tgSend(env, chatId, `📭 台账里还没有记录${q ? `（过滤：<code>${esc(q)}</code>` : ""}`, msgId);
      return;
    }
    const shown = rows.slice(-40);
    let body = shown.map(esc).join("\n");
    if (body.length > 3300) body = "…（已截断）\n" + body.slice(-3300);
    await tgSend(
      env,
      chatId,
      `🗂 <b>已领取台账</b>（共 ${rows.length} 条，显示最近 ${shown.length}）\n<pre>${body}</pre>`,
      msgId,
    );
  } catch (err) {
    await tgSend(env, chatId, `❌ 台账读取失败\n<code>${esc(err)}</code>`, msgId);
  }
};

async function claimPrecheck(env: Env, account = ""): Promise<string | null> {
  const data = await gh(env, "GET", `/repos/${repo(env)}/actions/runs?per_page=3`);
  const runs: any[] = data?.workflow_runs ?? [];
  const active = runs.find((r) => r.status === "in_progress" || r.status === "queued");
  if (active) {
    return `⏳ 已有任务在跑（#${active.run_number}，${active.status}）\n跑完会自动推送结果：<a href="${active.html_url}">查看</a>`;
  }

  const { current } = await fetchFreeGames();
  if (!current.length) return "📭 本周没有可领取的免费游戏";
  if (account) return null; // 指定账号时不做全局「已领过」判断
  if (!runs.length) return null;

  const last = runs[0];
  if (last.conclusion !== "success") return null;
  const created = Date.parse(last.created_at);
  const newestStart = Math.max(...current.map((g) => g.start));
  if (created < newestStart) return null;

  const titles = current.map((g) => esc(g.title)).join("、");
  const deadline = Math.min(...current.map((g) => g.end));
  return (
    `✅ 本周已经领过了\n\n🎮 ${titles}\n` +
    `上次成功：#${last.run_number}（${localTime(created)}）\n` +
    `本批截止：${localTime(deadline)}\n\n` +
    `确实要重跑就发 <code>/claim force</code>`
  );
}

const cmdClaim: Command = async (env, chatId, msgId, arg) => {
  const tokens = arg.trim().split(/\s+/).filter(Boolean);
  const forceTokens = new Set(["force", "强制", "重跑"]);
  const force = tokens.some((t) => forceTokens.has(t.toLowerCase()));
  const account = tokens.find((t) => !forceTokens.has(t.toLowerCase())) ?? "";

  if (!force) {
    try {
      const skip = await claimPrecheck(env, account);
      if (skip) {
        await tgSend(env, chatId, skip, msgId);
        return;
      }
    } catch (err) {
      console.log("claim precheck fail-open", String(err).slice(0, 200));
    }
  }

  const last = Number((await env.BOT_KV.get("claim:last")) || 0);
  const left = COOLDOWN - (Date.now() / 1000 - last);
  if (left > 0) {
    await tgSend(env, chatId, `⏳ 冷却中，还要等 ${Math.ceil(left)} 秒`, msgId);
    return;
  }
  await env.BOT_KV.put("claim:last", String(Date.now() / 1000), { expirationTtl: 3600 });

  try {
    const body: Record<string, unknown> = { ref: "master" };
    if (account) body.inputs = { account };
    await gh(env, "POST", `/repos/${repo(env)}/actions/workflows/${workflow(env)}/dispatches`, body);
    const suffix = account ? `\n账号：<code>${esc(account)}</code>` : "";
    await tgSend(
      env,
      chatId,
      `🚀 已触发领取任务${suffix}\n结果会在跑完后自动推送到这里（约 5–20 分钟）`,
      msgId,
    );
  } catch (err) {
    await tgSend(env, chatId, `❌ 触发失败\n<code>${esc(err)}</code>`, msgId);
  }
};

async function latestRun(env: Env): Promise<any> {
  const data = await gh(env, "GET", `/repos/${repo(env)}/actions/runs?per_page=1`);
  const runs: any[] = data?.workflow_runs ?? [];
  if (!runs.length) throw new Error("没有任何运行记录");
  return runs[0];
}

const cmdStatus: Command = async (env, chatId, msgId) => {
  try {
    const run = await latestRun(env);
    const state = run.conclusion || run.status;
    await tgSend(
      env,
      chatId,
      `📊 <b>最近一次运行</b>\n` +
        `状态：<b>${esc(state)}</b>\n` +
        `编号：#${run.run_number}\n` +
        `触发：${esc(run.event)}\n` +
        `开始：${localTime(Date.parse(run.created_at))}\n` +
        `链接：<a href="${run.html_url}">Actions</a>`,
      msgId,
    );
  } catch (err) {
    await tgSend(env, chatId, `❌ 查询失败\n<code>${esc(err)}</code>`, msgId);
  }
};

const ANSI = /\x1b\[[0-9;]*m/g;
const LOG_TS = /^\d{4}-\d{2}-\d{2}T[\d:.]+Z\s?/;

async function fetchRunLog(env: Env, runId: number): Promise<{ run: any; text: string }> {
  const jobsData = await gh(env, "GET", `/repos/${repo(env)}/actions/runs/${runId}/jobs`);
  const jobs: any[] = jobsData?.jobs ?? [];
  if (!jobs.length) throw new Error("这次运行没有 job 记录");
  const job = jobs.find((j) => j.name === "epic-gamer") ?? jobs[0];
  if (job.status !== "completed") throw new Error(`任务还在 ${job.status}，日志要等结束后才能下载`);

  const logUrl = `https://api.github.com/repos/${repo(env)}/actions/jobs/${job.id}/logs`;
  const res = await fetch(logUrl, {
    headers: {
      Authorization: `Bearer ${env.GH_TOKEN}`,
      Accept: "application/vnd.github+json",
      "User-Agent": "epic-bot-worker/1.0",
    },
    redirect: "manual",
    signal: AbortSignal.timeout(25000),
  });

  let text = "";
  if (res.status >= 300 && res.status < 400) {
    const location = res.headers.get("Location");
    if (!location) throw new Error("GitHub 未返回日志地址");
    const blob = await fetch(location, { signal: AbortSignal.timeout(40000) });
    if (!blob.ok) throw new Error(`日志下载失败 HTTP ${blob.status}`);
    text = await blob.text();
  } else if (res.ok) {
    text = await res.text();
  } else {
    throw new Error(`GitHub 返回 ${res.status}`);
  }

  return { run: null, text: text.replace(/^\uFEFF/, "") };
}

const cmdLogs: Command = async (env, chatId, msgId, arg) => {
  try {
    const run = await latestRun(env);
    const { text } = await fetchRunLog(env, run.id);
    const lines = text
      .split("\n")
      .map((ln) => ln.replace(ANSI, "").replace(LOG_TS, "").replace(/\r$/, "").trimEnd())
      .filter((ln) => ln.trim());

    const onlyErr = ["err", "error", "错误", "日志错误"].includes(arg.trim().toLowerCase());
    let picked: string[];
    let head: string;
    if (onlyErr) {
      picked = lines.filter((ln) => ln.includes("| ERROR") || ln.includes("| WARNING"));
      if (!picked.length) picked = ["（没有 ERROR / WARNING）"];
      head = `🚨 <b>#${run.run_number} 最近的错误</b>\n`;
    } else {
      picked = lines.slice(-60);
      head = `📜 <b>#${run.run_number} 日志尾部</b>\n`;
    }

    let body = picked.join("\n");
    if (body.length > 3200) body = "…（已截断）\n" + body.slice(-3200);
    await tgSend(env, chatId, `${head}<pre>${esc(body)}</pre>`, msgId);
  } catch (err) {
    await tgSend(env, chatId, `❌ 日志获取失败\n<code>${esc(err)}</code>`, msgId);
  }
};

const cmdCancel: Command = async (env, chatId, msgId) => {
  try {
    const run = await latestRun(env);
    if (!["in_progress", "queued"].includes(run.status)) {
      await tgSend(env, chatId, `没有正在运行的任务（最近一次：#${run.run_number}，${run.conclusion || run.status}）`, msgId);
      return;
    }
    await gh(env, "POST", `/repos/${repo(env)}/actions/runs/${run.id}/cancel`);
    await tgSend(env, chatId, `🛑 已请求取消 #${run.run_number}`, msgId);
  } catch (err) {
    await tgSend(env, chatId, `❌ 取消失败\n<code>${esc(err)}</code>`, msgId);
  }
};

const cmdAccount: Command = async (env, chatId, msgId) => {
  await tgSend(env, chatId, "👤 账号管理仍在本地 bot 上执行（需加密 GitHub secret）。\n在 Worker 上可用：/free /claimed /claim /status /logs /cancel", msgId);
};

function aggregateAccounts(rows: string[]): string[] {
  const map = new Map<
    string,
    { total: number; claimed: number; owned: number; last: string; games: string[] }
  >();
  for (const row of rows) {
    const parts = row.split("|").map((x) => x.trim());
    if (parts.length < 4) continue;
    const [date, account, game, status] = parts;
    const g = map.get(account) ?? { total: 0, claimed: 0, owned: 0, last: "", games: [] };
    g.total += 1;
    if (status === "已领取") g.claimed += 1;
    else g.owned += 1;
    if (date > g.last) g.last = date;
    if (game && !g.games.includes(game)) g.games.push(game);
    map.set(account, g);
  }
  return [...map.entries()].map(([account, g]) => {
    const games = g.games.slice(0, 8).join("; ") + (g.games.length > 8 ? " …" : "");
    return `${account} | ${g.total} | ${g.claimed} | ${g.owned} | ${g.last} | ${games}`;
  });
}

const cmdAccounts: Command = async (env, chatId, msgId) => {
  try {
    const base = `https://raw.githubusercontent.com/${repo(env)}/master`;
    const bust = `?t=${Math.floor(Date.now() / 60000)}`;
    let rows: string[] = [];
    const summary = await fetch(`${base}/claimed-accounts.txt${bust}`, {
      headers: { "User-Agent": "epic-bot-worker/1.0" },
      signal: AbortSignal.timeout(20000),
    });
    if (summary.ok) {
      rows = (await summary.text())
        .split("\n")
        .map((x) => x.trim())
        .filter((x) => x && !x.startsWith("#"));
    } else {
      // 兼容：汇总文件还没生成时，从明细现场汇总
      const ledger = await fetch(`${base}/claimed-games.txt${bust}`, {
        headers: { "User-Agent": "epic-bot-worker/1.0" },
        signal: AbortSignal.timeout(20000),
      });
      if (!ledger.ok) throw new Error(`HTTP ${ledger.status}`);
      const detail = (await ledger.text())
        .split("\n")
        .map((x) => x.trim())
        .filter((x) => x && !x.startsWith("#"));
      rows = aggregateAccounts(detail);
    }

    if (!rows.length) {
      await tgSend(env, chatId, "📭 还没有账号领取记录", msgId);
      return;
    }
    let body = rows.map(esc).join("\n");
    if (body.length > 3300) body = "…（已截断）\n" + body.slice(-3300);
    await tgSend(
      env,
      chatId,
      `👥 <b>账号领取汇总</b>（${rows.length} 个账号）\n<pre>${body}</pre>`,
      msgId,
    );
  } catch (err) {
    await tgSend(env, chatId, `❌ 汇总读取失败\n<code>${esc(err)}</code>`, msgId);
  }
};

const cmdHelp: Command = async (env, chatId, msgId) => {
  await tgSend(
    env,
    chatId,
    "🤖 <b>Epic 领取助手（Worker）</b>\n\n" +
      "/free — 查本周免费游戏\n" +
      "/claimed — 已领取台账（可加关键词）\n" +
      "/accounts — 按账号汇总（哪些账号领了哪些）\n" +
      "/claim — 触发领取\n" +
      "/claim force — 强制重跑\n" +
      "/claim 账号 — 只领指定账号（邮箱或片段）\n" +
      "/status — 最近一次运行\n" +
      "/logs — 日志尾部（/logs err 只看错误）\n" +
      "/cancel — 取消任务\n" +
      "/help — 帮助\n\n" +
      "中文别名：/免费 /已领 /领取 /状态 /日志 /取消",
    msgId,
  );
};

const ALIASES: Record<string, Command> = {
  "/free": cmdFree,
  "/免费": cmdFree,
  "/claimed": cmdClaimed,
  "/已领": cmdClaimed,
  "/已領": cmdClaimed,
  "/台账": cmdClaimed,
  "/accounts": cmdAccounts,
  "/账户": cmdAccounts,
  "/賬戶": cmdAccounts,
  "/账号领取": cmdAccounts,
  "/claim": cmdClaim,
  "/领取": cmdClaim,
  "/status": cmdStatus,
  "/状态": cmdStatus,
  "/logs": cmdLogs,
  "/日志": cmdLogs,
  "/cancel": cmdCancel,
  "/取消": cmdCancel,
  "/account": cmdAccount,
  "/账号": cmdAccount,
  "/help": cmdHelp,
  "/start": cmdHelp,
};

// ---------------------------------------------------------------- 入口

async function handleUpdate(env: Env, update: TelegramUpdate): Promise<void> {
  const message = update.message || update.edited_message;
  if (!message) return;
  const chatId = message.chat?.id;
  let text = (message.text || "").trim();
  if (text[0] === "／" || text[0] === "∕" || text[0] === "⁄") text = "/" + text.slice(1);
  if (!chatId || !text.startsWith("/")) return;

  const allowed = allowedChats(env);
  if (allowed.size && !allowed.has(chatId)) {
    console.log("deny chat", chatId);
    return;
  }

  const [rawCmd, ...rest] = text.split(/\s+/);
  const cmd = (rawCmd.split("@")[0] || "").toLowerCase();
  const handler = ALIASES[cmd];
  console.log("cmd", chatId, cmd);

  if (!handler) {
    await cmdHelp(env, chatId, message.message_id, "");
    return;
  }
  await handler(env, chatId, message.message_id, rest.join(" "));
}

export default {
  async fetch(request: Request, env: Env, ctx: ExecutionContext): Promise<Response> {
    const url = new URL(request.url);
    if (request.method === "GET" && url.pathname === "/") {
      return new Response("epic-bot worker alive");
    }
    if (request.method !== "POST" || url.pathname !== "/tg") {
      return new Response("not found", { status: 404 });
    }
    if (env.TG_SECRET && request.headers.get("X-Telegram-Bot-Api-Secret-Token") !== env.TG_SECRET) {
      return new Response("forbidden", { status: 403 });
    }

    let update: TelegramUpdate;
    try {
      update = (await request.json()) as TelegramUpdate;
    } catch {
      return new Response("bad request", { status: 400 });
    }

    // 幂等：同一个 update 不处理两次（Telegram 重推时）
    const key = `u:${update.update_id}`;
    if (update.update_id && (await env.BOT_KV.get(key))) {
      return new Response("ok");
    }
    if (update.update_id) {
      await env.BOT_KV.put(key, "1", { expirationTtl: 3600 });
    }

    ctx.waitUntil(
      handleUpdate(env, update).catch((err) => console.error("handleUpdate failed", String(err))),
    );
    return new Response("ok");
  },

  async scheduled(event: ScheduledEvent, env: Env): Promise<void> {
    const now = new Date();
    const monthDay = (now.getUTCMonth() + 1) * 100 + now.getUTCDate();
    const holiday = monthDay >= HOLIDAY_START || monthDay <= HOLIDAY_END;
    if (event.cron === "10 16 * * *" && !holiday) {
      console.log("non-holiday, skip daily trigger");
      return;
    }
    try {
      await gh(env, "POST", `/repos/${repo(env)}/actions/workflows/${workflow(env)}/dispatches`, {
        ref: "master",
      });
      console.log("dispatched", event.cron);
    } catch (err) {
      console.error("dispatch failed", String(err));
    }
  },
};
