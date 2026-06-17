# dailyReport

本项目用于按天汇总本机 Claude / Codex 使用记录，并在每天 21:00 通过 launchd 自动生成本地 Markdown 日报。

## 数据来源

- `~/.claude/projects/*/*.jsonl`：主数据源，包含用户输入、assistant 回复、工具调用和工具结果。
- `~/.claude/history.jsonl`：兜底数据源，只包含用户输入；脚本会与 projects 数据去重合并。
- `~/.claude/projects/*/*/subagents/*.jsonl`：Task 子任务日志，默认不作为用户消息来源，但会纳入执行线索。
- `~/.codex/history.jsonl`：Codex 用户输入，默认纳入。
- `~/.codex/sessions/YYYY/MM/DD/*.jsonl`：Codex 完整会话日志，默认纳入执行线索，并用 session `cwd` 归属项目。

报告会分三层输出：

- `AI 总结`：成果导向的自然语言日报。
- `详细记录`：按项目分组的用户活动。
- `执行线索`：assistant/tool 摘要，用于支撑“实际落地了什么”。
- `数据源诊断`：当前读取了多少 JSONL、history 补了多少消息、是否发现 subagent 日志。

## 手动运行

生成今天的报告：

```bash
/usr/bin/python3 generate_report.py --no-notify
```

生成指定日期：

```bash
/usr/bin/python3 generate_report.py --date 2026-06-12 --no-notify
```

只生成原始记录，不调用 Claude 总结：

```bash
/usr/bin/python3 generate_report.py --date 2026-06-12 --no-summarize --no-notify
```

只看数据源诊断：

```bash
/usr/bin/python3 generate_report.py --date 2026-06-12 --diagnose --no-notify
```

临时关闭 subagent 执行线索：

```bash
/usr/bin/python3 generate_report.py --date 2026-06-12 --no-subagents --no-notify
```

临时关闭 Codex 数据源：

```bash
/usr/bin/python3 generate_report.py --date 2026-06-12 --no-codex --no-notify
```

报告输出目录：

```text
reports/YYYY-MM-DD.md
```

## launchd

配置文件：

```text
com.example.dailyreport.plist
```

当前配置每天 21:00 触发，通过 `/usr/bin/osascript` 调用 `run_report.applescript`，再前台运行 `generate_report.py`，由 launchd 等待任务完成。这样可以绕开 launchd 环境下 PATH 不完整、stdin 阻塞和部分 macOS 权限问题，同时保证 `logs/run-launchd.log` 能实时写入。

> ⚠️ **部署前必做**：把 `com.example.dailyreport.plist` 和 `run_report.applescript` 里的 `/path/to/dailyReport` 全部替换为本机仓库根目录的绝对路径，例如 `/Users/yourname/Documents/pro/dailyReport`。

加载或更新：

```bash
cp com.example.dailyreport.plist ~/Library/LaunchAgents/com.example.dailyreport.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.dailyreport.plist
```

手动触发：

```bash
launchctl kickstart -k gui/$(id -u)/com.example.dailyreport
```

查看状态：

```bash
launchctl print gui/$(id -u)/com.example.dailyreport
```

卸载：

```bash
launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.example.dailyreport.plist
```

## 日志

- `logs/run-launchd.log`：launchd 实际触发后的主日志。
- `logs/launchd-stdout.log` / `logs/launchd-stderr.log`：launchd 标准输出与错误输出。
- `logs/run-YYYYMMDD.log`：`run.sh` 包装脚本日志。

## 验证

运行测试：

```bash
/usr/bin/python3 -m unittest discover -s tests
```
