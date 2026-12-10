#!/usr/bin/env bash
# 修复 git 在透明代理 / fake-ip 环境下的 TLS 中断
#
# 症状：
#   fatal: unable to access 'https://github.com/...':
#   TLS connect error: error:0A000126:SSL routines::unexpected eof while reading
#
# 原因：路由器/网关做了透明代理，域名被解析到 198.18.0.0/15（fake-ip 段），
#       长连接的 TLS 握手会被中间设备提前 RST。curl 单次请求通常没事，
#       git 的并发 + keep-alive 长连接就很容易被打断。
#
# 用法：bash scripts/fix-git-network.sh [--proxy http://127.0.0.1:7890]
set -euo pipefail

PROXY=""
if [ "${1:-}" = "--proxy" ] && [ -n "${2:-}" ]; then
  PROXY="$2"
fi

echo "== 应用 git 传输层配置 =="
git config --global http.version HTTP/1.1      # 关掉 HTTP/2 多路复用，减少中间设备打断
git config --global http.postBuffer 157286400  # 150MB，大 pack 一次推完
git config --global http.lowSpeedLimit 1000
git config --global http.lowSpeedTime 60       # 低于 1KB/s 持续 60s 才判定超时
git config --global http.maxRequests 1         # 串行请求，别并发建连
git config --global core.compression 0         # 不压缩，CPU 省下来给 TLS

if [ -n "$PROXY" ]; then
  echo "== 显式走代理 $PROXY =="
  git config --global http.proxy "$PROXY"
  git config --global https.proxy "$PROXY"
fi

echo
echo "== 当前配置 =="
git config --global --get-regexp '^(http|core\.compression)\.' || true

echo
echo "== 连通性自检 =="
if command -v curl >/dev/null 2>&1; then
  curl -sI -m 10 https://github.com -o /dev/null \
    -w "github.com  %{http_code}  %{time_total}s\n" || echo "github.com 不可达"
fi

echo
echo "提示：配置只影响 git。若仍频繁失败，说明网关代理本身不稳，"
echo "      可在稳定网络下重试，或给 git 换 SSH："
echo "      git remote set-url origin git@github.com:<owner>/<repo>.git"
