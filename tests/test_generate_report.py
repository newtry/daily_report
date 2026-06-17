import json
import sys
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import generate_report as report


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")


def iso_ts(hour: int, minute: int = 0) -> str:
    return f"2026-06-12T{hour:02d}:{minute:02d}:00.000Z"


def ms_ts(hour: int, minute: int = 0) -> int:
    dt = datetime(2026, 6, 12, hour, minute, tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def sec_ts(hour: int, minute: int = 0) -> int:
    dt = datetime(2026, 6, 12, hour, minute, tzinfo=timezone.utc)
    return int(dt.timestamp())


class GenerateReportTests(unittest.TestCase):
    def test_load_activity_merges_history_and_extracts_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            projects = base / "projects"
            history = base / "history.jsonl"
            session = projects / "-tmp-demo" / "s1.jsonl"
            internal_session = projects / "-tmp-demo" / "internal.jsonl"

            internal_prompt = (
                f"{report.INTERNAL_MARKER} 你是我的工作日报助手。"
                "详细记录（自动汇总） 直接输出 Markdown " + "x" * 600
            )
            write_jsonl(session, [
                {
                    "type": "user",
                    "message": {"content": "做功能 A"},
                    "timestamp": iso_ts(1),
                    "cwd": "/tmp/demo",
                    "sessionId": "s1",
                },
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {"type": "thinking", "thinking": "skip me"},
                            {"type": "tool_use", "name": "Write", "input": {"file_path": "/tmp/demo/docs/a.md"}},
                            {"type": "text", "text": "已写入 /tmp/demo/docs/a.md"},
                        ]
                    },
                    "timestamp": iso_ts(1, 1),
                    "sessionId": "s1",
                },
                {
                    "type": "user",
                    "message": {"content": [{"type": "tool_result", "content": "File updated"}]},
                    "toolUseResult": {"type": "update", "filePath": "/tmp/demo/docs/a.md"},
                    "timestamp": iso_ts(1, 2),
                    "sessionId": "s1",
                },
                {
                    "type": "user",
                    "message": {"content": "This session is being continued from a previous conversation."},
                    "timestamp": iso_ts(2),
                    "cwd": "/tmp/demo",
                    "sessionId": "s1",
                },
                {
                    "type": "user",
                    "message": {"content": internal_prompt},
                    "timestamp": iso_ts(3),
                    "cwd": "/tmp/demo",
                    "sessionId": "s1",
                },
            ])

            write_jsonl(history, [
                {
                    "display": "做功能 A",
                    "timestamp": ms_ts(1),
                    "project": "/tmp/demo",
                    "sessionId": "s1",
                },
                {
                    "display": "history only",
                    "timestamp": ms_ts(4),
                    "project": "/tmp/demo",
                    "sessionId": "h1",
                },
            ])
            write_jsonl(internal_session, [
                {
                    "type": "user",
                    "message": {"content": internal_prompt},
                    "timestamp": iso_ts(5),
                    "cwd": "/tmp/demo",
                    "sessionId": "internal",
                },
                {
                    "type": "assistant",
                    "message": {"content": [{"type": "text", "text": "should not leak"}]},
                    "timestamp": iso_ts(5, 1),
                    "sessionId": "internal",
                },
            ])

            records, evidence = report.load_activity(projects, history, include_codex=False)
            displays = [r["display"] for r in records]
            evidence_text = "\n".join(e["display"] for e in evidence)

            self.assertEqual(displays.count("做功能 A"), 1)
            self.assertIn("history only", displays)
            self.assertFalse(any(report.INTERNAL_MARKER in d for d in displays))
            self.assertTrue(any(r["kind"] == "resume" for r in records))
            self.assertIn("Write", evidence_text)
            self.assertIn("/tmp/demo/docs/a.md", evidence_text)
            self.assertNotIn("should not leak", evidence_text)

    def test_diagnostics_reports_history_supplement(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            projects = base / "projects"
            history = base / "history.jsonl"
            session = projects / "-tmp-demo" / "s1.jsonl"
            write_jsonl(session, [
                {
                    "type": "user",
                    "message": {"content": "project msg"},
                    "timestamp": iso_ts(1),
                    "cwd": "/tmp/demo",
                    "sessionId": "s1",
                }
            ])
            write_jsonl(history, [
                {
                    "display": "history msg",
                    "timestamp": ms_ts(2),
                    "project": "/tmp/demo",
                    "sessionId": "h1",
                }
            ])

            records, evidence = report.load_activity(projects, history, include_codex=False)
            diag = report.collect_diagnostics(
                projects,
                history,
                records,
                evidence,
                date(2026, 6, 12),
                include_history=True,
                include_subagents=False,
            )

            self.assertEqual(diag["top_file_count"], 1)
            self.assertEqual(diag["records_today"], 2)
            self.assertEqual(diag["records_source_today"]["history"], 1)
            self.assertTrue(any("history.jsonl" in w for w in diag["warnings"]))

    def test_subagent_evidence_is_loaded_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            projects = base / "projects"
            history = base / "history.jsonl"
            history.write_text("", encoding="utf-8")
            session = projects / "-tmp-demo" / "s1.jsonl"
            subagent = projects / "-tmp-demo" / "s1" / "subagents" / "sub1.jsonl"

            write_jsonl(session, [
                {
                    "type": "user",
                    "message": {"content": "主会话用户输入"},
                    "timestamp": iso_ts(1),
                    "cwd": "/tmp/demo",
                    "sessionId": "s1",
                }
            ])
            write_jsonl(subagent, [
                {
                    "type": "user",
                    "message": {"content": "subagent 内部提示不应作为用户消息"},
                    "timestamp": iso_ts(1, 1),
                    "cwd": "/tmp/demo",
                    "sessionId": "sub1",
                },
                {
                    "type": "assistant",
                    "message": {"content": [{"type": "text", "text": "subagent 完成文件核对"}]},
                    "timestamp": iso_ts(1, 2),
                    "sessionId": "sub1",
                },
            ])

            records, evidence = report.load_activity(projects, history, include_codex=False)
            displays = [r["display"] for r in records]
            subagent_evidence = [e for e in evidence if e["source"] == "subagents"]

            self.assertEqual(displays, ["主会话用户输入"])
            self.assertEqual(len(subagent_evidence), 1)
            self.assertIn("subagent 完成文件核对", subagent_evidence[0]["display"])

    def test_codex_history_and_session_evidence_are_loaded(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            projects = base / "projects"
            projects.mkdir(parents=True)
            history = base / "claude-history.jsonl"
            history.write_text("", encoding="utf-8")
            codex_history = base / "codex" / "history.jsonl"
            codex_sessions = base / "codex" / "sessions"
            session_id = "019ebad4-69f6-7521-807a-9812b6aa92d5"
            session_file = codex_sessions / "2026" / "06" / "12" / f"rollout-2026-06-12T15-55-43-{session_id}.jsonl"

            write_jsonl(codex_history, [
                {
                    "session_id": session_id,
                    "ts": sec_ts(2),
                    "text": "当前还缺少codex的记录读取 sk-abcdefghijklmnopqrstuvwxyz",
                }
            ])
            write_jsonl(session_file, [
                {
                    "timestamp": iso_ts(2),
                    "type": "session_meta",
                    "payload": {"id": session_id, "cwd": "/tmp/codex-demo"},
                },
                {
                    "timestamp": iso_ts(2, 1),
                    "type": "event_msg",
                    "payload": {"type": "agent_message", "message": "我先定位 Codex 本地记录。"},
                },
                {
                    "timestamp": iso_ts(2, 2),
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "name": "exec_command",
                        "arguments": json.dumps({"cmd": "ls -la /tmp/codex-demo"}),
                    },
                },
                {
                    "timestamp": iso_ts(2, 3),
                    "type": "response_item",
                    "payload": {"type": "function_call_output", "output": "done"},
                },
            ])

            records, evidence = report.load_activity(
                projects,
                history,
                codex_history_file=codex_history,
                codex_sessions_dir=codex_sessions,
                include_codex=True,
            )
            displays = [r["display"] for r in records]
            evidence_text = "\n".join(e["display"] for e in evidence)

            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["project"], "/tmp/codex-demo")
            self.assertEqual(records[0]["source"], "codex_history")
            self.assertIn("sk-***", displays[0])
            self.assertIn("Codex assistant", evidence_text)
            self.assertIn("ls -la /tmp/codex-demo", evidence_text)
            self.assertIn("done", evidence_text)


if __name__ == "__main__":
    unittest.main()
