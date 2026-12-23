#!/bin/bash
cd "$(dirname "$0")" || exit 1
URL="http://127.0.0.1:8765/"
check_service() { /usr/bin/env python3 -B -m video_flow.healthcheck; }
check_service
state=$?
if [ "$state" -eq 1 ]; then
  echo "端口 8765 上的服务不是目标项目目录（或是旧版服务）；请先核对并安全重启，未打开看板。"
  exit 1
fi
if [ "$state" -eq 2 ]; then
  mkdir -p "$HOME/Library/Logs/video-flow"
  nohup /usr/bin/env python3 -B -m video_flow.server >>"$HOME/Library/Logs/video-flow/server.log" 2>&1 </dev/null &
  for _ in {1..40}; do
    check_service
    state=$?
    [ "$state" -ne 2 ] && break
    sleep .25
  done
fi
if [ "$state" -eq 0 ]; then
  open "$URL"
else
  echo "启动失败、端口被占用或项目目录不匹配，请检查 ~/Library/Logs/video-flow/server.log"
  exit 1
fi
