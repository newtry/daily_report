#!/bin/bash
# launchd 调用的包装脚本
# - 设置 PATH 防止 cron/launchd 环境下找不到 claude
# - 切到脚本所在目录保证相对路径生效
# - 日志同时输出到 launchd 日志和本地日志

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOG_DIR="$SCRIPT_DIR/logs"
mkdir -p "$LOG_DIR"
LOG_FILE="$LOG_DIR/run-$(date '+%Y%m%d').log"

# 必要的 PATH：确保能找到 python3 和 claude
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:$PATH"

{
  echo "===== [$(date '+%Y-%m-%d %H:%M:%S')] 开始生成日报 ====="
  /usr/bin/python3 "$SCRIPT_DIR/generate_report.py" "$@"
  echo "===== [$(date '+%Y-%m-%d %H:%M:%S')] 完成 ====="
} >> "$LOG_FILE" 2>&1
