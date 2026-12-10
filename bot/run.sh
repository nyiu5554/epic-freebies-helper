#!/usr/bin/env bash
# 启动 bot（纯标准库，不需要 venv）
set -euo pipefail
cd "$(dirname "$0")"
exec python3 bot.py
