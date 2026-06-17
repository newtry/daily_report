on run argv
    -- 前台执行比 nohup 后台化更可靠，launchd 会等待 osascript 结束。
    -- stdin 指向 /dev/null，避免 claude -p 等待输入；PYTHONUNBUFFERED 让日志实时落盘。
    -- ⚠️ 部署前请把下方两处 /path/to/dailyReport 改成本机仓库根目录的绝对路径
    do shell script "/usr/bin/env PYTHONUNBUFFERED=1 /usr/bin/python3 /path/to/dailyReport/generate_report.py < /dev/null > /path/to/dailyReport/logs/run-launchd.log 2>&1"
end run
