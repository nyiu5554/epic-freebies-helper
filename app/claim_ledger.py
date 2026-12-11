# -*- coding: utf-8 -*-
"""已领取游戏台账（claimed-games.txt）。

每个账号一行，按 `账号 + 游戏链接` 去重，供 bot 的 /已领 指令和人工核对使用。
文件格式：

    # date | account | game | status | url
    2026-12-11 23:20 | yic***@gmail.com | Skull and Bones Deluxe Edition | 已领取 | https://...
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

HEADER = "# date | account | game | status | url"
ACCOUNTS_HEADER = "# account | total | claimed | in_library | last | games"


def _parse_key(line: str) -> str | None:
    if not line or line.startswith("#") or "|" not in line:
        return None
    parts = [p.strip() for p in line.split("|")]
    if len(parts) < 3:
        return None
    account = parts[1]
    tail = parts[-1] if len(parts) >= 5 else parts[2]
    return f"{account}|{tail}"


def record_claims(
    path: str | Path,
    account: str,
    entries: list[dict],
    *,
    now: datetime | None = None,
) -> int:
    """追加去重后的领取记录，返回新增行数。

    entries: [{"title": str, "url": str | None, "status": str | None}, ...]
    """
    ledger = Path(path)
    lines: list[str] = []
    seen: set[str] = set()

    if ledger.exists():
        for raw in ledger.read_text(encoding="utf-8").splitlines():
            if not raw.strip():
                continue
            lines.append(raw)
            key = _parse_key(raw)
            if key:
                seen.add(key)

    if not lines:
        lines = [HEADER]

    ts = (now or datetime.now(timezone.utc).astimezone()).strftime("%Y-%m-%d %H:%M")
    added = 0
    for entry in entries:
        title = (entry.get("title") or "").strip()
        url = (entry.get("url") or "").strip()
        if not title:
            continue
        key = f"{account}|{url or title}"
        if key in seen:
            continue
        seen.add(key)
        status = (entry.get("status") or "已领取").strip()
        lines.append(f"{ts} | {account} | {title} | {status} | {url}".rstrip(" |"))
        added += 1

    if added:
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return added


def summarize_ledger(ledger_path: str | Path, out_path: str | Path) -> int:
    """按账号汇总台账，写出 claimed-accounts.txt，返回账号数。"""
    ledger = Path(ledger_path)
    groups: dict[str, dict] = {}

    if ledger.exists():
        for raw in ledger.read_text(encoding="utf-8").splitlines():
            if not raw.strip() or raw.startswith("#") or "|" not in raw:
                continue
            parts = [p.strip() for p in raw.split("|")]
            if len(parts) < 4:
                continue
            date, account, game, status = parts[0], parts[1], parts[2], parts[3]
            group = groups.setdefault(
                account, {"total": 0, "claimed": 0, "owned": 0, "last": "", "games": []}
            )
            group["total"] += 1
            if status == "已领取":
                group["claimed"] += 1
            else:
                group["owned"] += 1
            group["last"] = max(group["last"], date)
            if game and game not in group["games"]:
                group["games"].append(game)

    lines = [ACCOUNTS_HEADER]
    for account, group in groups.items():
        games = "; ".join(group["games"][:8])
        if len(group["games"]) > 8:
            games += " …"
        lines.append(
            f"{account} | {group['total']} | {group['claimed']} | "
            f"{group['owned']} | {group['last']} | {games}"
        )

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return len(groups)
