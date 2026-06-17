#!/usr/bin/env python3
"""
Claude 每日工作报告生成器

合并 ~/.claude/history.jsonl 与 ~/.claude/projects/*/*.jsonl 中的用户活动，
补充 assistant/tool 执行线索，再调用 `claude -p` 生成成果导向的日报。
"""

from __future__ import annotations  # 让 str | None / list[dict] 等注解在 Py3.9 下也能跑

import argparse
import json
import re
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

# ---------- 常量 ----------
PROJECTS_DIR = Path.home() / ".claude" / "projects"
HISTORY_FILE = Path.home() / ".claude" / "history.jsonl"
CODEX_DIR = Path.home() / ".codex"
CODEX_HISTORY_FILE = CODEX_DIR / "history.jsonl"
CODEX_SESSIONS_DIR = CODEX_DIR / "sessions"
SCRIPT_DIR = Path(__file__).resolve().parent
REPORTS_DIR = SCRIPT_DIR / "reports"
LOG_DIR = SCRIPT_DIR / "logs"
LOCAL_TZ = timezone(timedelta(hours=8))  # CST，必要时可改为自动检测
CLAUDE_CLI = "/opt/homebrew/bin/claude"   # 用绝对路径避免 launchd 环境 PATH 问题
EVIDENCE_TEXT_LIMIT = 320
SECRET_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9_-]{16,}"),
]

# 内部 marker：本脚本调 claude -p 时的 prompt 开头带这个，
# 下次扫 jsonl 时遇到同开头的 user 消息直接跳过，避免"自己生成的总结 prompt"被当成用户消息抓回来。
INTERNAL_MARKER = "[dailyreport-internal]"

# SDK/CLI 在 session 上下文超长时会自动注入"续接摘要"作为新一条 user 消息，
# 这不是用户的真实输入，要过滤掉。判断：开头是 "This session is being continued"。
SESSION_CONTINUATION_PREFIX = "This session is being continued"


# ---------- 数据层 ----------
def _iter_project_files(root: Path = PROJECTS_DIR, include_subagents: bool = True):
    """遍历 ~/.claude/projects 下的 session jsonl。

    subagents 是 Task 工具派生的内部子任务，不把它们当作用户输入来源；
    默认只把其中 assistant/tool 结果作为执行线索。
    """
    if not root.exists():
        print(f"[WARN] projects 目录不存在: {root}", file=sys.stderr)
        return
    for jsonl_path in sorted(root.glob("*/*.jsonl")):
        yield jsonl_path, False
    if include_subagents:
        for jsonl_path in sorted(root.glob("*/*/subagents/*.jsonl")):
            yield jsonl_path, True


def _decode_project_dir(encoded: str) -> str:
    """
    把 -Users-username-Documents-foo 还原成 /Users/username/Documents/foo

    CLI 的编码规则很简单：路径开头的 / 变 -，其他字符保留（包括 . _ 空格）。
    缺陷：路径里的 - 会被搞混（无法区分 "/a-b" 和 "/a/b"），但绝大多数项目路径
    不会同时含 / 和 -，所以实践中问题不大。
    """
    if not encoded:
        return "(未知)"
    if encoded.startswith("-"):
        chunks = [p for p in encoded[1:].split("-") if p]
        if not chunks:
            return "/"

        # 尽量按真实文件系统还原路径。Claude 的目录编码没有转义 '-'，
        # 所以 /a-b 与 /a/b 本来就不可完全区分；存在路径优先能覆盖常见项目名含 '-' 的情况。
        current = Path("/")
        restored: list[str] = []
        i = 0
        while i < len(chunks):
            matched: tuple[str, int] | None = None
            for j in range(len(chunks), i, -1):
                name = "-".join(chunks[i:j])
                if (current / name).exists():
                    matched = (name, j)
                    break
            if not matched:
                restored.append("-".join(chunks[i:]))
                return "/" + "/".join(restored)
            name, next_i = matched
            restored.append(name)
            current = current / name
            i = next_i
        return str(current)
    return encoded


def _parse_iso(ts_str: str) -> datetime | None:
    """解析 jsonl 里的 ISO 8601 时间戳（带 Z）"""
    if not isinstance(ts_str, str):
        return None
    try:
        return datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


def _parse_history_ts(value) -> datetime | None:
    """解析 history.jsonl 里的毫秒时间戳。"""
    try:
        if isinstance(value, str):
            value = float(value)
        if not isinstance(value, (int, float)):
            return None
        return datetime.fromtimestamp(value / 1000, tz=timezone.utc)
    except (OSError, OverflowError, ValueError):
        return None


def _parse_epoch_seconds(value) -> datetime | None:
    """解析 Codex history.jsonl 里的秒级时间戳。"""
    try:
        if isinstance(value, str):
            value = float(value)
        if not isinstance(value, (int, float)):
            return None
        return datetime.fromtimestamp(value, tz=timezone.utc)
    except (OSError, OverflowError, ValueError):
        return None


def _redact_secrets(text: str) -> str:
    for pattern in SECRET_PATTERNS:
        text = pattern.sub("sk-***", text)
    return text


def _clean_inline(text: str) -> str:
    """压成适合 Markdown 单行展示的文本。"""
    text = _redact_secrets(text)
    return " ".join(text.replace("\r", " ").replace("\n", " ").split())


def _truncate(text: str, limit: int = EVIDENCE_TEXT_LIMIT) -> str:
    text = _clean_inline(text)
    if len(text) <= limit:
        return text
    return text[:limit] + "..."


def _is_internal_summary_prompt(content: str) -> bool:
    """识别本脚本发给 Claude 的总结 prompt，避免报告把自己吞进去。"""
    if content.startswith(INTERNAL_MARKER):
        return True
    if len(content) <= 500:
        return False
    markers = [
        "你是我的工作日报助手",
        "详细记录（自动汇总）",
        "直接输出 Markdown",
    ]
    return all(m in content for m in markers)


def _is_real_user_text(content: str) -> bool:
    if not isinstance(content, str):
        return False
    if not content.strip():
        return False
    if content.lstrip().startswith(SESSION_CONTINUATION_PREFIX):
        return False
    if _is_internal_summary_prompt(content):
        return False
    return True


def _is_real_user_prompt(r: dict) -> bool:
    """
    判定一条 user 记录是不是"真实的用户输入"。
    排除：
      - tool_result（content 是 list）
      - 系统提醒（isMeta=True）
      - 本脚本自己生成的总结 prompt（INTERNAL_MARKER 开头）
      - 空内容
    注意：上下文续接（"This session is being continued..."）不算真实输入，
          但代表用户活动（resume 了 session），由调用方另行特殊处理。
    """
    if r.get("type") != "user":
        return False
    if r.get("isMeta"):
        return False
    msg = r.get("message") or {}
    content = msg.get("content")
    if not isinstance(content, str):
        return False  # tool_result / 附件都是 list
    return _is_real_user_text(content)


def _is_session_continuation(r: dict) -> bool:
    """是否 SDK/CLI 注入的"上下文续接摘要"（user resume session 触发的）"""
    if r.get("type") != "user":
        return False
    msg = r.get("message") or {}
    content = msg.get("content")
    if not isinstance(content, str):
        return False
    return content.lstrip().startswith(SESSION_CONTINUATION_PREFIX)


def _encoded_project_name(jsonl_path: Path, is_subagent: bool) -> str:
    if is_subagent and len(jsonl_path.parents) >= 3:
        return jsonl_path.parents[2].name
    return jsonl_path.parent.name


def _find_session_cwd(jsonl_path: Path, is_subagent: bool) -> str:
    """用 session 内第一条真实 user 记录的 cwd 作为项目归属。"""
    try:
        with jsonl_path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if r.get("type") != "user" or _is_session_continuation(r):
                    continue
                content = (r.get("message") or {}).get("content")
                if isinstance(content, str) and r.get("cwd"):
                    return r["cwd"]
    except OSError:
        pass
    return _decode_project_dir(_encoded_project_name(jsonl_path, is_subagent))


def _session_starts_with_internal_prompt(jsonl_path: Path) -> bool:
    """内部 claude -p 总结会产生独立 session；整条 session 都不应进入日报证据。"""
    try:
        with jsonl_path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    continue

                if r.get("type") == "queue-operation":
                    content = r.get("content")
                    if isinstance(content, str) and content.strip():
                        return _is_internal_summary_prompt(content)

                if r.get("type") != "user":
                    continue
                content = (r.get("message") or {}).get("content")
                if not isinstance(content, str) or not content.strip():
                    continue
                if content.lstrip().startswith(SESSION_CONTINUATION_PREFIX):
                    continue
                return _is_internal_summary_prompt(content)
    except OSError:
        return False
    return False


def _format_tool_use(block: dict) -> str | None:
    name = block.get("name")
    if not name:
        return None
    args = block.get("input") or {}
    if not isinstance(args, dict):
        return f"调用工具 {name}"

    target = (
        args.get("file_path")
        or args.get("path")
        or args.get("pattern")
        or args.get("glob")
        or args.get("query")
    )
    if name in {"Bash", "exec_command"} and args.get("command"):
        target = args.get("command")
    if name == "TodoWrite" and isinstance(args.get("todos"), list):
        target = f"{len(args['todos'])} 个待办项"
    if target:
        return f"调用工具 {name}: `{_truncate(str(target), 180)}`"
    return f"调用工具 {name}"


def _extract_assistant_summary(r: dict) -> str | None:
    msg = r.get("message") or {}
    content = msg.get("content")
    parts: list[str] = []

    if isinstance(content, str):
        text = content.strip()
        if text and text != "No response requested.":
            parts.append(f"assistant 回复: {_truncate(text)}")
    elif isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            block_type = block.get("type")
            if block_type == "thinking":
                continue
            if block_type == "text" and block.get("text"):
                text = str(block["text"]).strip()
                if text == "No response requested.":
                    continue
                parts.append(f"assistant 回复: {_truncate(text)}")
            elif block_type == "tool_use":
                formatted = _format_tool_use(block)
                if formatted:
                    parts.append(formatted)

    if not parts:
        return None
    if len(parts) > 4:
        return "；".join(parts[:4]) + f"；另有 {len(parts) - 4} 条 assistant/tool 线索"
    return "；".join(parts)


def _extract_tool_result_summary(r: dict) -> str | None:
    tool_result = r.get("toolUseResult")
    if isinstance(tool_result, dict):
        file_path = tool_result.get("filePath") or tool_result.get("path")
        result_type = tool_result.get("type")
        if file_path:
            prefix = f"工具结果 {result_type}: " if result_type else "工具结果: "
            return prefix + f"`{file_path}`"
        content = tool_result.get("content")
        if isinstance(content, str) and content.strip():
            return f"工具结果: {_truncate(content)}"

    content = (r.get("message") or {}).get("content")
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            text = block.get("content")
            if isinstance(text, str) and text.strip():
                return f"工具结果: {_truncate(text)}"
    return None


def load_project_activity(
    root: Path = PROJECTS_DIR,
    include_subagents: bool = True,
) -> tuple[list[dict], list[dict]]:
    """
    从 ~/.claude/projects 提取用户活动与执行线索。

    顶层 session 里的 user 记录用于"详细记录"；assistant/tool 记录用于"执行线索"，
    帮助日报总结识别实际读写了哪些文件、调用了哪些工具、最终回复了什么。

    包含两类：
      - 真实用户输入（type=user, content 是 str, 非 isMeta、非本脚本自指 prompt）
      - 上下文续接注入（"This session is being continued..."）——代表用户 resume 了
        session，是有意义的活动，但内容是 SDK 注入的摘要而非用户写的，用 kind 标记

    项目归属：用 session 里**第一个非续接的 user 记录**的 cwd 字段。
    后续 resume 时 cwd 字段可能切到子目录，但不影响这个 session 的项目归属。
    """
    records: list[dict] = []
    evidence: list[dict] = []
    for jsonl_path, is_subagent in _iter_project_files(root, include_subagents=include_subagents):
        if _session_starts_with_internal_prompt(jsonl_path):
            continue
        session_id = jsonl_path.stem
        session_cwd = _find_session_cwd(jsonl_path, is_subagent)

        # 第二遍：正常扫所有 user 活动
        try:
            with jsonl_path.open("r", encoding="utf-8") as f:
                for lineno, line in enumerate(f, 1):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        r = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    ts = _parse_iso(r.get("timestamp"))
                    if not ts:
                        continue
                    msg = r.get("message") or {}
                    content = msg.get("content")

                    if r.get("type") == "user" and isinstance(content, str) and not is_subagent and _is_real_user_prompt(r):
                        records.append({
                            "display": content,
                            "project": session_cwd,
                            "sessionId": session_id,
                            "timestamp": ts,
                            "kind": "user",
                            "source": "projects",
                            "sourcePath": str(jsonl_path),
                            "sourceLine": lineno,
                        })
                    elif r.get("type") == "user" and isinstance(content, str) and not is_subagent and _is_session_continuation(r):
                        records.append({
                            "display": f"[会话上下文续接] user resume 了该 session（SDK 注入 {len(content)} 字符的对话摘要，跳过）",
                            "project": session_cwd,
                            "sessionId": session_id,
                            "timestamp": ts,
                            "kind": "resume",
                            "source": "projects",
                            "sourcePath": str(jsonl_path),
                            "sourceLine": lineno,
                        })
                    elif r.get("type") == "assistant":
                        summary = _extract_assistant_summary(r)
                        if summary:
                            evidence.append({
                                "display": summary,
                                "project": session_cwd,
                                "sessionId": session_id,
                                "timestamp": ts,
                                "kind": "assistant",
                                "source": "subagents" if is_subagent else "projects",
                                "sourcePath": str(jsonl_path),
                                "sourceLine": lineno,
                            })
                    elif r.get("type") == "user" and isinstance(content, list):
                        summary = _extract_tool_result_summary(r)
                        if summary:
                            evidence.append({
                                "display": summary,
                                "project": session_cwd,
                                "sessionId": session_id,
                                "timestamp": ts,
                                "kind": "tool_result",
                                "source": "subagents" if is_subagent else "projects",
                                "sourcePath": str(jsonl_path),
                                "sourceLine": lineno,
                            })
        except OSError as e:
            print(f"[WARN] 读 {jsonl_path} 失败: {e}", file=sys.stderr)
    return records, evidence


def load_history_records(history_file: Path = HISTORY_FILE) -> list[dict]:
    """从 ~/.claude/history.jsonl 补充用户输入，作为 projects 数据源的兜底。"""
    records: list[dict] = []
    if not history_file.exists():
        return records

    try:
        with history_file.open("r", encoding="utf-8") as f:
            for lineno, line in enumerate(f, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    continue
                display = r.get("display")
                if not _is_real_user_text(display):
                    continue
                ts = _parse_history_ts(r.get("timestamp"))
                if not ts:
                    continue
                pasted = r.get("pastedContents")
                if isinstance(pasted, dict) and pasted:
                    display = f"{display} [含粘贴内容 {len(pasted)} 段]"
                records.append({
                    "display": display,
                    "project": r.get("project") or "(无项目)",
                    "sessionId": r.get("sessionId"),
                    "timestamp": ts,
                    "kind": "user",
                    "source": "history",
                    "sourcePath": str(history_file),
                    "sourceLine": lineno,
                })
    except OSError as e:
        print(f"[WARN] 读 {history_file} 失败: {e}", file=sys.stderr)
    return records


def _iter_codex_session_files(root: Path = CODEX_SESSIONS_DIR):
    """遍历 ~/.codex/sessions/YYYY/MM/DD/*.jsonl。"""
    if not root.exists():
        print(f"[WARN] Codex sessions 目录不存在: {root}", file=sys.stderr)
        return
    for jsonl_path in sorted(root.glob("*/*/*/*.jsonl")):
        yield jsonl_path


def _codex_session_id_from_path(path: Path) -> str:
    stem = path.stem
    if stem.startswith("rollout-") and len(stem) >= 36:
        return stem[-36:]
    return stem


def _codex_content_text(content) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for item in content:
        if not isinstance(item, dict):
            continue
        if item.get("type") in {"output_text", "text"} and item.get("text"):
            parts.append(str(item["text"]))
    return "\n".join(parts)


def _format_codex_tool_call(payload: dict) -> str | None:
    name = payload.get("name")
    if not name:
        return None
    args = payload.get("arguments")
    if args is None:
        args = payload.get("input")

    parsed = None
    if isinstance(args, str):
        try:
            parsed = json.loads(args)
        except json.JSONDecodeError:
            parsed = None
    elif isinstance(args, dict):
        parsed = args

    target = None
    if isinstance(parsed, dict):
        target = (
            parsed.get("cmd")
            or parsed.get("command")
            or parsed.get("path")
            or parsed.get("file_path")
            or parsed.get("pattern")
        )
    if target is None and isinstance(args, str):
        target = args
    if target:
        return f"Codex 调用工具 {name}: `{_truncate(str(target), 220)}`"
    return f"Codex 调用工具 {name}"


def _extract_codex_evidence(payload: dict) -> tuple[str, str] | None:
    payload_type = payload.get("type")

    if payload_type == "agent_message":
        message = payload.get("message")
        if isinstance(message, str) and message.strip():
            return "assistant", f"Codex assistant: {_truncate(message)}"

    if payload_type in {"function_call", "custom_tool_call"}:
        summary = _format_codex_tool_call(payload)
        if summary:
            return "tool_call", summary

    if payload_type in {"function_call_output", "custom_tool_call_output"}:
        output = payload.get("output")
        if isinstance(output, str) and output.strip():
            return "tool_result", f"Codex 工具结果: {_truncate(output)}"

    return None


def load_codex_session_activity(
    root: Path = CODEX_SESSIONS_DIR,
) -> tuple[dict[str, str], list[dict]]:
    """从 ~/.codex/sessions 提取 session cwd 映射与 Codex 执行线索。"""
    session_projects: dict[str, str] = {}
    evidence: list[dict] = []

    for jsonl_path in _iter_codex_session_files(root):
        session_id = _codex_session_id_from_path(jsonl_path)
        session_cwd = "(Codex)"
        try:
            with jsonl_path.open("r", encoding="utf-8") as f:
                for lineno, line in enumerate(f, 1):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        r = json.loads(line)
                    except json.JSONDecodeError:
                        continue

                    payload = r.get("payload") or {}
                    if not isinstance(payload, dict):
                        continue

                    if r.get("type") == "session_meta":
                        session_id = payload.get("id") or session_id
                        if payload.get("cwd"):
                            session_cwd = payload["cwd"]
                            session_projects[session_id] = session_cwd
                        continue

                    if r.get("type") == "turn_context" and payload.get("cwd"):
                        session_cwd = payload["cwd"]
                        session_projects[session_id] = session_cwd
                        continue

                    ts = _parse_iso(r.get("timestamp"))
                    if not ts:
                        continue

                    extracted = _extract_codex_evidence(payload)
                    if not extracted:
                        continue
                    kind, display = extracted
                    evidence.append({
                        "display": display,
                        "project": session_cwd,
                        "sessionId": session_id,
                        "timestamp": ts,
                        "kind": kind,
                        "source": "codex_sessions",
                        "sourcePath": str(jsonl_path),
                        "sourceLine": lineno,
                    })
        except OSError as e:
            print(f"[WARN] 读 {jsonl_path} 失败: {e}", file=sys.stderr)

        session_projects.setdefault(session_id, session_cwd)
    return session_projects, evidence


def load_codex_history_records(
    history_file: Path = CODEX_HISTORY_FILE,
    session_projects: dict[str, str] | None = None,
) -> list[dict]:
    """从 ~/.codex/history.jsonl 提取 Codex 用户输入。"""
    records: list[dict] = []
    session_projects = session_projects or {}
    if not history_file.exists():
        return records

    try:
        with history_file.open("r", encoding="utf-8") as f:
            for lineno, line in enumerate(f, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    continue

                display = r.get("text")
                if not _is_real_user_text(display):
                    continue
                ts = _parse_epoch_seconds(r.get("ts"))
                if not ts:
                    continue
                session_id = r.get("session_id")
                records.append({
                    "display": _redact_secrets(display),
                    "project": session_projects.get(session_id) or "(Codex)",
                    "sessionId": session_id,
                    "timestamp": ts,
                    "kind": "user",
                    "source": "codex_history",
                    "sourcePath": str(history_file),
                    "sourceLine": lineno,
                })
    except OSError as e:
        print(f"[WARN] 读 {history_file} 失败: {e}", file=sys.stderr)
    return records


def _record_key(r: dict) -> tuple:
    ts = r.get("timestamp")
    minute = int(ts.timestamp() // 60) if isinstance(ts, datetime) else None
    display = _clean_inline(str(r.get("display") or ""))[:500]
    return (r.get("sessionId"), r.get("kind"), minute, display)


def _dedupe_records(records: list[dict]) -> list[dict]:
    seen = set()
    out = []
    for r in records:
        key = _record_key(r)
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


def load_activity(
    root: Path = PROJECTS_DIR,
    history_file: Path = HISTORY_FILE,
    codex_history_file: Path = CODEX_HISTORY_FILE,
    codex_sessions_dir: Path = CODEX_SESSIONS_DIR,
    include_history: bool = True,
    include_subagents: bool = True,
    include_codex: bool = True,
) -> tuple[list[dict], list[dict]]:
    """加载所有可用活动：用户活动 + assistant/tool 执行线索。"""
    project_records, evidence = load_project_activity(root, include_subagents=include_subagents)
    history_records = load_history_records(history_file) if include_history else []
    codex_records: list[dict] = []
    codex_evidence: list[dict] = []
    if include_codex:
        codex_session_projects, codex_evidence = load_codex_session_activity(codex_sessions_dir)
        codex_records = load_codex_history_records(codex_history_file, codex_session_projects)
    return _dedupe_records(project_records + history_records + codex_records), evidence + codex_evidence


def load_sessions(root: Path = PROJECTS_DIR) -> list[dict]:
    """向后兼容：返回合并后的用户活动。"""
    records, _ = load_activity(root=root)
    return records


def filter_by_date(records: list[dict], target_date: datetime.date) -> list[dict]:
    """只保留 target_date 当天（CST 00:00 ~ 24:00）的记录"""
    start = datetime.combine(target_date, datetime.min.time(), tzinfo=LOCAL_TZ)
    end = start + timedelta(days=1)
    out = []
    for r in records:
        ts = r.get("timestamp")
        if not isinstance(ts, datetime):
            continue
        local_ts = ts.astimezone(LOCAL_TZ)
        if start <= local_ts < end:
            r["_local_time"] = local_ts
            out.append(r)
    out.sort(key=lambda x: x["_local_time"])
    return out


def group_by_project(records: list[dict]) -> dict[str, list[dict]]:
    """按 project 分组，组内按时间排序"""
    groups: dict[str, list[dict]] = defaultdict(list)
    for r in records:
        project = r.get("project") or "(无项目)"
        groups[project].append(r)
    return dict(sorted(groups.items(), key=lambda kv: -len(kv[1])))


# ---------- 渲染层 ----------
def project_label(path: str) -> str:
    """把 /Users/username/Documents/some-project 变成 some-project"""
    if not path or path == "(无项目)":
        return path
    return Path(path).name or path


def format_raw(groups: dict[str, list[dict]], target_date: datetime.date) -> str:
    """把分组数据渲染成结构化 Markdown（无 AI 参与的部分）"""
    total = sum(len(v) for v in groups.values())
    lines = [
        f"## 详细记录（自动汇总）",
        "",
        f"- 报告日期：**{target_date.isoformat()}**",
        f"- 项目数：**{len(groups)}**",
        f"- 用户消息总数：**{total}**",
        "",
    ]
    if total == 0:
        lines.append("_今天没有与 Claude/Codex 的交互记录。_")
        return "\n".join(lines)

    for project, items in groups.items():
        label = project_label(project)
        sessions = {it.get("sessionId") for it in items if it.get("sessionId")}
        lines.append(f"### 📁 {label}")
        lines.append(f"- 项目路径：`{project}`")
        lines.append(f"- 会话数：**{len(sessions)}**　消息数：**{len(items)}**")
        lines.append("")
        lines.append("| 时间 | 消息 |")
        lines.append("|------|------|")
        for it in items:
            t = it["_local_time"].strftime("%H:%M")
            msg = _clean_inline(it.get("display") or "").replace("|", "\\|").strip()
            if len(msg) > 200:
                msg = msg[:200] + "…"
            lines.append(f"| {t} | {msg} |")
        lines.append("")
    return "\n".join(lines)


def format_evidence(groups: dict[str, list[dict]], target_date: datetime.date, max_per_project: int = 30) -> str:
    """渲染 assistant/tool 执行线索，供 AI 总结与人工排查使用。"""
    total = sum(len(v) for v in groups.values())
    lines = [
        "## 执行线索（assistant/tool 摘要）",
        "",
        f"- 报告日期：**{target_date.isoformat()}**",
        f"- 线索总数：**{total}**",
        "",
    ]
    if total == 0:
        lines.append("_今天没有可用的 assistant/tool 执行线索。_")
        return "\n".join(lines)

    kind_label = {
        "assistant": "assistant",
        "tool_call": "tool_call",
        "tool_result": "tool_result",
    }
    for project, items in groups.items():
        label = project_label(project)
        sessions = {it.get("sessionId") for it in items if it.get("sessionId")}
        lines.append(f"### 📁 {label}")
        lines.append(f"- 项目路径：`{project}`")
        lines.append(f"- 会话数：**{len(sessions)}**　线索数：**{len(items)}**")
        lines.append("")

        if len(items) > max_per_project:
            head_count = max_per_project // 2
            tail_count = max_per_project - head_count
            selected = [*items[:head_count], None, *items[-tail_count:]]
            omitted = len(items) - max_per_project
        else:
            selected = items
            omitted = 0

        for it in selected:
            if it is None:
                lines.append(f"- _中间省略 {omitted} 条线索_")
                continue
            t = it["_local_time"].strftime("%H:%M")
            kind = kind_label.get(it.get("kind"), it.get("kind") or "unknown")
            msg = _truncate(it.get("display") or "", 260)
            lines.append(f"- `{t}` **{kind}**：{msg}")
        lines.append("")
    return "\n".join(lines)


def _count_jsonl_lines(path: Path) -> int:
    if not path.exists():
        return 0
    try:
        with path.open("r", encoding="utf-8") as f:
            return sum(1 for _ in f)
    except OSError:
        return 0


def _format_counter(counter: Counter) -> str:
    if not counter:
        return "无"
    return "，".join(f"`{k}` {v}" for k, v in sorted(counter.items()))


def collect_diagnostics(
    root: Path,
    history_file: Path,
    records: list[dict],
    evidence: list[dict],
    target_date: datetime.date,
    include_history: bool,
    include_subagents: bool,
    codex_history_file: Path | None = None,
    codex_sessions_dir: Path | None = None,
    include_codex: bool = False,
) -> dict:
    """收集数据源覆盖情况，避免只看报告内容时误判遗漏来源。"""
    top_files = list(root.glob("*/*.jsonl")) if root.exists() else []
    subagent_files = list(root.glob("*/*/subagents/*.jsonl")) if root.exists() else []
    today_records = filter_by_date(records, target_date)
    today_evidence = filter_by_date(evidence, target_date)

    warnings: list[str] = []
    today_history_count = Counter(r.get("source") for r in today_records).get("history", 0)
    if today_history_count:
        warnings.append(f"history.jsonl 为今日补充了 {today_history_count} 条去重后的用户消息。")
    if subagent_files and not include_subagents:
        warnings.append(f"发现 {len(subagent_files)} 个 subagent JSONL；当前已通过 --no-subagents 禁用。")
    if not include_history and history_file.exists():
        warnings.append("已禁用 history.jsonl 合并，可能漏掉只写入 history 的客户端消息。")

    codex_session_files = (
        list(codex_sessions_dir.glob("*/*/*/*.jsonl"))
        if include_codex and codex_sessions_dir and codex_sessions_dir.exists()
        else []
    )
    codex_history_exists = bool(include_codex and codex_history_file and codex_history_file.exists())
    if include_codex and not codex_history_exists:
        warnings.append("未找到 Codex history.jsonl，Codex 用户输入可能无法纳入。")
    if include_codex and not codex_session_files:
        warnings.append("未找到 Codex sessions JSONL，Codex 执行线索可能无法纳入。")

    return {
        "root": str(root),
        "top_file_count": len(top_files),
        "subagent_file_count": len(subagent_files),
        "history_exists": history_file.exists(),
        "history_size": history_file.stat().st_size if history_file.exists() else 0,
        "history_line_count": _count_jsonl_lines(history_file),
        "records_total": len(records),
        "records_today": len(today_records),
        "records_source_total": Counter(r.get("source") or "unknown" for r in records),
        "records_source_today": Counter(r.get("source") or "unknown" for r in today_records),
        "evidence_total": len(evidence),
        "evidence_today": len(today_evidence),
        "evidence_source_total": Counter(r.get("source") or "unknown" for r in evidence),
        "evidence_source_today": Counter(r.get("source") or "unknown" for r in today_evidence),
        "include_history": include_history,
        "include_subagents": include_subagents,
        "include_codex": include_codex,
        "codex_sessions_dir": str(codex_sessions_dir) if codex_sessions_dir else "",
        "codex_session_file_count": len(codex_session_files),
        "codex_history_exists": codex_history_exists,
        "codex_history_size": codex_history_file.stat().st_size if codex_history_exists else 0,
        "codex_history_line_count": _count_jsonl_lines(codex_history_file) if codex_history_exists else 0,
        "warnings": warnings,
    }


def format_diagnostics(diag: dict, target_date: datetime.date) -> str:
    lines = [
        "## 数据源诊断",
        "",
        f"- 报告日期：**{target_date.isoformat()}**",
        f"- Claude projects 目录：`{diag['root']}`",
        f"- Claude 顶层 session JSONL：**{diag['top_file_count']}** 个",
        f"- Claude subagent JSONL：**{diag['subagent_file_count']}** 个（当前{'已纳入执行线索' if diag['include_subagents'] else '未纳入'}）",
        f"- Claude history.jsonl：**{'存在' if diag['history_exists'] else '不存在'}**，大小 **{diag['history_size']}** bytes，行数 **{diag['history_line_count']}**",
        f"- Codex sessions 目录：`{diag['codex_sessions_dir'] or '未启用'}`",
        f"- Codex session JSONL：**{diag['codex_session_file_count']}** 个（当前{'已纳入' if diag['include_codex'] else '未启用'}）",
        f"- Codex history.jsonl：**{'存在' if diag['codex_history_exists'] else '不存在/未启用'}**，大小 **{diag['codex_history_size']}** bytes，行数 **{diag['codex_history_line_count']}**",
        f"- 用户活动：总计 **{diag['records_total']}** 条，今日 **{diag['records_today']}** 条",
        f"- 今日用户活动来源：{_format_counter(diag['records_source_today'])}",
        f"- 执行线索：总计 **{diag['evidence_total']}** 条，今日 **{diag['evidence_today']}** 条",
        f"- 今日执行线索来源：{_format_counter(diag['evidence_source_today'])}",
    ]
    if diag["warnings"]:
        lines.append("- 诊断提示：" + "；".join(diag["warnings"]))
    return "\n".join(lines)


def build_summary_prompt(
    raw_md: str,
    target_date: datetime.date,
    project_dirs: list[str] | None = None,
    evidence_md: str = "",
    diagnostics_md: str = "",
) -> str:
    """构造给 claude CLI 的总结 prompt

    project_dirs: 各 session 的项目绝对路径（去重后），传给 AI 让它主动 ls/Read 探查磁盘
    """
    project_hint = ""
    if project_dirs:
        items = "\n".join(f"- `{p}`" for p in project_dirs)
        project_hint = f"""

## 今日涉及的项目目录（你可以主动用 Read/Bash 探查）

下面是今日涉及的项目绝对路径。你**应当**用 `ls` 或 `Read` 工具查看这些目录下的文件，**作为成果/产出段的可信证据**（例如 dailyReport 目录里 `ls` 能看到 `generate_report.py` / `*.plist` / `*.applescript` 等真实落盘文件，把这些具体文件名写进成果段）。

{items}

- 当前工作目录就是 dailyReport 根目录，相对路径访问即可
- 其他项目（如 guanyi）用绝对路径访问
- 如果某个目录 ls 失败（如权限不足），明确说"该目录未能探查"，不要瞎猜
"""
    return f"""{INTERNAL_MARKER} 你是我的工作日报助手。下面是 {target_date.isoformat()} 我在 Claude/Codex 中的原始用户记录、assistant/tool 执行线索与数据源诊断。
**重要前提**：原始记录只包含用户输入；执行线索来自 assistant 回复、工具调用、工具结果。汇报内容需要优先基于执行线索里的文件路径、工具结果、最终回复来判断实际成果，再结合用户消息里的需求、错误信息、resume 次数和修正反馈。
{project_hint}

## 关键原则：成果必须可追溯、必须给出文件/路径证据

**禁止使用模糊措辞**。下列表达**一律视为不合格**：
- ❌ "V1 文档" / "原方案" / "现有方案" / "新方案" / "相关代码" / "调整后的设计"
- ❌ "梳理了 X 模块" / "实现了某个功能" / "做了一个 demo"
- ❌ "完成了代码 review" / "调整了字段" / "优化了逻辑"
- ❌ "生成了日报脚本" / "配置了定时任务"

**必须**做到：
- ✅ 引用文档/方案 → **给出完整绝对路径**（如 `/Users/username/Downloads/_租户计费与席位管理V1.md`）
- ✅ 引用代码 → 给出**类名.方法名 / 函数名 / 字段名**（如 `PayOrder.payOrderNo`、`PayOrder.payOrderId`）
- ✅ 引用产出物 → 区分"**用户提到了**" vs "**磁盘上确认存在**"（落盘证据从上面的项目目录探查里拿）
- ✅ 引用 bug → 给出**错误信息原文**（如 `Operation not permitted`、`com.apple.provenance`）

**怎么做到**：
1. 用户消息里出现的所有文件路径、函数名、字段名 → **全部**保留并复用到"成果"段
2. 执行线索里的 `Read` / `Write` / `Edit` / `Bash` / 工具结果 → 用来识别真实读写过的文件、跑过的命令、遇到的错误
3. 对**当前工作目录所在的项目**（dailyReport）→ **必须**用 `ls -la` 探查，把磁盘上确认存在的文件（`generate_report.py`、`com.example.dailyreport.plist`、`run_report.applescript` 等）写进"成果"段
4. 对**其他项目**（如 `/Users/username/Documents/another-project`）→ 尽量 `ls` 一下看看仓库里有什么，把命中的文档/代码路径写进成果
5. 任何无法落盘到具体文件/路径的"成果" → 必须标注"**用户提到，未在本次会话中确认落盘**"

## 写作优先级（从高到低）

### P0 — 核心工作成果（**最重要**）
今天**实际落地**了什么？信号源：
- 用户提到的**文件路径**（如 `/Users/.../xxx.md`）→ 推断读了什么 / 写了什么
- 执行线索里的**工具调用 / 工具结果 / assistant 最终回复** → 优先用来确认落盘产物和真实解决路径
- **函数名 / 类名 / 字段名 / 错误信息**（如 `payOrderNo`、`com.apple.provenance`、`launchctl`）→ 推断具体技术决策
- **同一 session 多次 resume** + **跨度大**（如 14:13 → 22:55 resume 4 次）→ 说明任务重、上下文长、推进了非平凡的工作
- 用户**对结果的反复追问 / 修正**（如"不对，guanyi 不可能只有 7 条"）→ 反映踩坑过程

成果包括但不限于：
- 写出的**文档/方案/代码**（带文件路径或仓库相对路径）—— **从项目目录探查里拿证据**
- 做出的**关键决策**（字段语义厘清、架构选型、方案取舍）—— 字段语义要给出**字段名 + 类型 + 业务含义**
- 完成的**需求点 / 功能点**
- 修复的**Bug**（含根因）—— 错误信息原文 + 根因

### P1 — 核心问题与解决路径
今天踩了哪些坑？**必须**按"现象 → 排查过程 → 最终方案"三段式写：
- **现象**：报错原文（保留 `/usr/bin/...` 之类的细节）、用户反馈的具体不满
- **排查**：试过哪些方案、为什么失败（如 xattr 失败、PATH 不全）
- **结论**：最终怎么解决的 / 还没解决

如果一整天没遇到问题，**这部分可以省略或一笔带过**，不要硬凑。

### P2 — 阻塞与待跟进
今天**没解决**的事，必须是可执行的具体项（"明天要 X，因为 Y"），不要写"需要继续完善"这种空话。

### P3 — 明日建议
1-3 条**具体行动项**，每条带"做什么 + 为什么"。

## 输出结构（严格遵守）

### 1. 今日概览
2-3 句话，说清"主要在做什么 + 关键节点"。

### 2. 按项目分类

每个项目一节，按以下子标题写：
- **工作内容**：从用户输入反推的实际推进
- **核心成果**（如有）：**每条都带文件路径 / 函数名 / 字段名 / 错误信息**，区分"落盘"vs"用户提及"
- **核心问题与解决**（如有）：**三段式** — 现象 → 排查 → 结论

### 3. 关键产出清单
具体产物列表（文档/代码/方案/决策），每条带**文件路径**或**一句话决策**。

### 4. 阻塞与待跟进
可执行的具体项。

### 5. 明日建议
1-3 条带"做什么 + 为什么"。

## 写作风格

- **简洁、具体、有信息密度**。禁止"做了 X、做了 Y、做了 Z"的口水账。
- **文件路径、函数名、错误信息、配置项尽量保留原文**（如 `com.apple.provenance`、`/opt/homebrew/bin/claude`、`payOrderNo`）。
- 纯连通性测试（如"用一个词回答：你好"）**合并成一两句**带过，不要单独列。
- 直接输出 Markdown 内容，**不要**"以下是分析"、"好的，我帮你总结"等开场白。

---

原始记录：

{raw_md}

执行线索：

{evidence_md}

数据源诊断：

{diagnostics_md}
"""


# ---------- Claude CLI 调用 ----------
def call_claude_summary(prompt: str, timeout: int = 300) -> str | None:
    """调用 `claude -p` 生成总结。失败返回 None。"""
    if not Path(CLAUDE_CLI).exists():
        print(f"[WARN] 未找到 {CLAUDE_CLI}，跳过 AI 总结", file=sys.stderr)
        return None
    try:
        result = subprocess.run(
            [CLAUDE_CLI, "-p", prompt],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if result.returncode != 0:
            print(f"[WARN] claude CLI 返回非 0: {result.stderr[:500]}", file=sys.stderr)
            return None
        out = result.stdout.strip()
        if not out:
            stderr = result.stderr.strip()
            suffix = f" stderr: {stderr[:500]}" if stderr else ""
            print(f"[WARN] claude CLI 返回空输出（exit=0）。{suffix}", file=sys.stderr)
            return None
        return out
    except subprocess.TimeoutExpired:
        print(f"[WARN] claude CLI 超时（{timeout}s）", file=sys.stderr)
        return None
    except Exception as e:
        print(f"[WARN] 调用 claude CLI 异常: {e}", file=sys.stderr)
        return None


# ---------- 输出 ----------
def save_report(content: str, target_date: datetime.date) -> Path:
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    out_path = REPORTS_DIR / f"{target_date.isoformat()}.md"
    out_path.write_text(content, encoding="utf-8")
    return out_path


def load_previous_summary(target_date: datetime.date) -> str | None:
    """读取同日报告里上一版可用 AI 总结，避免临时额度/网络失败覆盖好结果。"""
    out_path = REPORTS_DIR / f"{target_date.isoformat()}.md"
    if not out_path.exists():
        return None
    try:
        content = out_path.read_text(encoding="utf-8")
    except OSError:
        return None

    start_marker = "## AI 总结\n\n"
    end_marker = "\n\n---"
    start = content.find(start_marker)
    if start < 0:
        return None
    start += len(start_marker)
    end = content.find(end_marker, start)
    if end < 0:
        return None

    summary = content[start:end].strip()
    invalid_prefixes = (
        "_（AI 总结生成失败",
        "_（已跳过",
        "_（当日无记录",
    )
    if not summary or summary.startswith(invalid_prefixes):
        return None
    return summary


def notify_mac(out_path: Path, target_date: datetime.date) -> None:
    """发 macOS 通知"""
    title = f"日报已生成 · {target_date.isoformat()}"
    msg = str(out_path)
    script = f'display notification "{msg}" with title "{title}"'
    try:
        subprocess.run(["osascript", "-e", script], check=False, timeout=5)
    except Exception as e:
        print(f"[WARN] 通知失败: {e}", file=sys.stderr)


# ---------- 主流程 ----------
def main() -> int:
    parser = argparse.ArgumentParser(description="生成 Claude/Codex 每日工作报告")
    parser.add_argument("--date", help="指定日期 YYYY-MM-DD，默认今天")
    parser.add_argument("--no-summarize", action="store_true", help="跳过 AI 总结，只输出原始数据")
    parser.add_argument("--no-notify", action="store_true", help="不发送 macOS 通知")
    parser.add_argument("--diagnose", action="store_true", help="只输出数据源诊断，不生成报告")
    parser.add_argument("--no-history", action="store_true", help="不合并 ~/.claude/history.jsonl")
    parser.add_argument("--no-codex", action="store_true", help="不合并 ~/.codex/history.jsonl 与 ~/.codex/sessions")
    subagent_group = parser.add_mutually_exclusive_group()
    subagent_group.add_argument(
        "--include-subagents",
        dest="include_subagents",
        action="store_true",
        default=True,
        help="把 Claude subagent JSONL 纳入执行线索（默认）",
    )
    subagent_group.add_argument(
        "--no-subagents",
        dest="include_subagents",
        action="store_false",
        help="不纳入 Claude subagent JSONL 执行线索",
    )
    parser.add_argument("--no-diagnostics", action="store_true", help="报告中不附加数据源诊断")
    args = parser.parse_args()

    if args.date:
        target_date = datetime.strptime(args.date, "%Y-%m-%d").date()
    else:
        target_date = datetime.now(LOCAL_TZ).date()

    print(f"[INFO] 生成 {target_date.isoformat()} 的报告…")
    records, evidence = load_activity(
        include_history=not args.no_history,
        include_subagents=args.include_subagents,
        include_codex=not args.no_codex,
    )
    today = filter_by_date(records, target_date)
    today_evidence = filter_by_date(evidence, target_date)
    groups = group_by_project(today)
    evidence_groups = group_by_project(today_evidence)
    raw_md = format_raw(groups, target_date)
    evidence_md = format_evidence(evidence_groups, target_date)
    previous_summary = load_previous_summary(target_date)
    diagnostics = collect_diagnostics(
        PROJECTS_DIR,
        HISTORY_FILE,
        records,
        evidence,
        target_date,
        include_history=not args.no_history,
        include_subagents=args.include_subagents,
        codex_history_file=CODEX_HISTORY_FILE,
        codex_sessions_dir=CODEX_SESSIONS_DIR,
        include_codex=not args.no_codex,
    )
    diagnostics_md = format_diagnostics(diagnostics, target_date)

    print(
        f"[INFO] 已加载用户活动 {len(records)} 条、执行线索 {len(evidence)} 条；"
        f"今日用户活动 {len(today)} 条、执行线索 {len(today_evidence)} 条"
    )
    if args.diagnose:
        print(diagnostics_md)
        return 0

    if args.no_summarize:
        summary_section = "## AI 总结\n\n_（已跳过）_\n\n"
    elif not today and not today_evidence:
        summary_section = "## AI 总结\n\n_（当日无记录）_\n\n"
    else:
        # 收集今日涉及的项目绝对路径（去重、过滤空值），传给 AI 让它主动 ls 探查
        project_dirs = sorted({
            r.get("project")
            for r in [*today, *today_evidence]
            if r.get("project") and r.get("project") != "(无项目)"
        })
        print(
            f"[INFO] 调用 Claude CLI 总结 {len(today)} 条用户活动 + "
            f"{len(today_evidence)} 条执行线索（{len(project_dirs)} 个项目目录）…"
        )
        prompt = build_summary_prompt(
            raw_md,
            target_date,
            project_dirs=project_dirs,
            evidence_md=evidence_md,
            diagnostics_md=diagnostics_md,
        )
        summary = call_claude_summary(prompt)
        if summary:
            summary_section = f"## AI 总结\n\n{summary}\n\n"
        elif previous_summary:
            summary_section = (
                "## AI 总结\n\n"
                "_（本次 AI 总结生成失败，沿用上一版 AI 总结）_\n\n"
                f"{previous_summary}\n\n"
            )
        else:
            summary_section = "## AI 总结\n\n_（AI 总结生成失败，请查看原始记录）_\n\n"

    detail_sections = [raw_md, evidence_md]
    if not args.no_diagnostics:
        detail_sections.append(diagnostics_md)
    details_md = "\n\n".join(detail_sections)

    final = (
        f"# AI 每日工作报告 · {target_date.isoformat()}\n\n"
        f"> 自动生成于 {datetime.now(LOCAL_TZ).strftime('%Y-%m-%d %H:%M:%S %Z')}\n\n"
        f"{summary_section}"
        f"---\n\n"
        f"{details_md}"
    )

    out_path = save_report(final, target_date)
    print(f"[OK] 报告已保存: {out_path}")

    if not args.no_notify:
        notify_mac(out_path, target_date)

    return 0


if __name__ == "__main__":
    sys.exit(main())
