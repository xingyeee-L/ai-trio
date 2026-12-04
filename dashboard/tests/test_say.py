import json
import os
import unittest
from datetime import timedelta

from test_dashboard import NOW, FixtureTest, set_mtime
from collector import say_text


def write_rows(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
    set_mtime(path, NOW - timedelta(seconds=5))


def claude_reply(at, ident, text, reason="end_turn"):
    return {"type": "assistant", "timestamp": at, "message": {
        "id": ident, "model": "claude-opus-5-5", "stop_reason": reason,
        "usage": {"input_tokens": 1, "output_tokens": 1},
        "content": [{"type": "thinking", "thinking": "不该出现"}, {"type": "text", "text": text}]}}


class SayTextTests(unittest.TestCase):
    def test_skips_headings_code_and_tables_and_strips_markdown(self):
        text = "## 结论\n\n```\ncode\n```\n| a | b |\n- **桌宠** 已经装好，[看这里](http://x)。后面还有一句。"
        self.assertEqual(say_text(text), "桌宠 已经装好，看这里。")

    def test_long_line_is_cut_with_ellipsis(self):
        self.assertEqual(say_text("长" * 80), "长" * 59 + "…")

    def test_short_first_sentence_keeps_the_rest(self):
        self.assertEqual(say_text("好的！我来看看这个问题"), "好的！我来看看这个问题")

    def test_empty_or_non_text(self):
        self.assertIsNone(say_text(""))
        self.assertIsNone(say_text("```\nonly code\n```"))
        self.assertIsNone(say_text(None))


class SayTests(FixtureTest):
    def test_claude_latest_text_across_sessions_ignoring_subagents(self):
        write_rows(self.claude / "p" / "a.jsonl", [claude_reply("2026-12-03T00:10:00.000Z", "m1", "旧的回复。")])
        write_rows(self.claude / "p" / "b.jsonl", [
            claude_reply("2026-12-03T00:19:00.000Z", "m2", "**新的**回复在这里。"),
            {"type": "assistant", "timestamp": "2026-12-03T00:19:30.000Z", "message": {
                "id": "m3", "stop_reason": "tool_use", "usage": {"input_tokens": 1, "output_tokens": 1},
                "content": [{"type": "tool_use", "name": "Bash", "input": {}}]}},
        ])
        write_rows(self.claude / "p" / "b" / "subagents" / "s.jsonl",
                   [claude_reply("2026-12-03T00:20:00.000Z", "m4", "子代理的话不显示。")])
        say = self.collector().snapshot(NOW)["agents"]["claude"]["say"]
        self.assertEqual(say, {"at": "2026-12-03T00:19:00.000Z", "text": "新的回复在这里。"})

    def test_codex_assistant_message_and_task_complete(self):
        path = self.codex / "2026" / "12" / "03" / "rollout-x.jsonl"
        write_rows(path, [
            {"timestamp": "2026-12-03T00:15:00.000Z", "type": "session_meta",
             "payload": {"id": "s1", "originator": "codex_exec"}},
            {"timestamp": "2026-12-03T00:16:00.000Z", "type": "response_item",
             "payload": {"type": "message", "role": "assistant",
                         "content": [{"type": "output_text", "text": "我先看一下代码。"}]}},
            {"timestamp": "2026-12-03T00:16:30.000Z", "type": "response_item",
             "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "用户的话"}]}},
            {"timestamp": "2026-12-03T00:17:00.000Z", "type": "event_msg",
             "payload": {"type": "task_complete", "last_agent_message": "## 结果\n改好了，测试都过了。"}},
        ])
        say = self.collector().snapshot(NOW)["agents"]["codex"]["say"]
        self.assertEqual(say, {"at": "2026-12-03T00:17:00.000Z", "text": "改好了，测试都过了。"})

    def test_codex_assistant_message_alone_and_agent_message_alone(self):
        day = self.codex / "2026" / "12" / "03"
        write_rows(day / "rollout-a.jsonl", [
            {"timestamp": "2026-12-03T00:16:00.000Z", "type": "response_item",
             "payload": {"type": "message", "role": "assistant",
                         "content": [{"type": "output_text", "text": "我先看一下代码。"}]}},
        ])
        self.assertEqual(self.collector().snapshot(NOW)["agents"]["codex"]["say"]["text"], "我先看一下代码。")
        write_rows(day / "rollout-b.jsonl", [
            {"timestamp": "2026-12-03T00:17:00.000Z", "type": "event_msg",
             "payload": {"type": "agent_message", "message": "正在跑测试。"}},
        ])
        self.assertEqual(self.collector().snapshot(NOW)["agents"]["codex"]["say"]["text"], "正在跑测试。")

    def test_import_today_does_not_count_yesterdays_usage_as_today(self):
        path = self.codex / "2026" / "12" / "03" / "rollout-mixed.jsonl"
        write_rows(path, [
            {"timestamp": "2026-12-02T10:00:00.000Z", "type": "session_meta",
             "payload": {"id": "s3", "originator": "Codex Desktop"}},
            {"timestamp": "2026-12-02T10:00:00.000Z", "type": "event_msg",
             "payload": {"type": "token_count", "info": {"total_token_usage": {
                 "input_tokens": 100, "cached_input_tokens": 20, "output_tokens": 30}}}},
            {"timestamp": "2026-12-03T00:10:00.000Z", "type": "event_msg",
             "payload": {"type": "task_started", "turn_id": "external-import-turn-1"}},
            {"timestamp": "2026-12-03T00:10:00.000Z", "type": "event_msg",
             "payload": {"type": "task_complete", "turn_id": "external-import-turn-1"}},
        ])
        self.assertEqual(self.collector().snapshot(NOW)["agents"]["codex"]["today"]["tokens"], 0)

    def test_codex_turns_imported_from_another_ai_are_not_codex_work(self):
        path = self.codex / "2026" / "12" / "03" / "rollout-import.jsonl"
        write_rows(path, [
            {"timestamp": "2026-12-03T00:15:00.000Z", "type": "session_meta",
             "payload": {"id": "s2", "originator": "Codex Desktop"}},
            {"timestamp": "2026-12-03T00:20:00.000Z", "type": "event_msg",
             "payload": {"type": "task_started", "turn_id": "external-import-turn-1"}},
            {"timestamp": "2026-12-03T00:20:00.000Z", "type": "response_item",
             "payload": {"type": "message", "role": "assistant",
                         "content": [{"type": "output_text", "text": "这是 Claude 说的话。"}]}},
            {"timestamp": "2026-12-03T00:20:00.000Z", "type": "event_msg",
             "payload": {"type": "agent_message", "message": "也是 Claude 说的。"}},
            {"timestamp": "2026-12-03T00:20:00.000Z", "type": "event_msg",
             "payload": {"type": "task_complete", "turn_id": "external-import-turn-1", "last_agent_message": None}},
        ])
        codex = self.collector().snapshot(NOW)["agents"]["codex"]
        self.assertIsNone(codex["say"])
        self.assertEqual(codex["today"]["calls"], 0)
        self.assertEqual(codex["state"], "rest")

    def test_claude_last_prompt_row_without_prompt_is_not_an_error(self):
        write_rows(self.claude / "p" / "c.jsonl", [
            {"type": "last-prompt", "lastPrompt": "帮我看看"},
            claude_reply("2026-12-03T00:19:00.000Z", "m5", "看好了。"),
            {"type": "last-prompt", "leafUuid": "x", "sessionId": "y"},
        ])
        snapshot = self.collector().snapshot(NOW)
        self.assertEqual(snapshot["errors"], [])
        self.assertEqual(snapshot["agents"]["claude"]["state"], "wait")
        self.assertEqual(snapshot["agents"]["claude"]["task"], "帮我看看")

    def event_rows(self, log):
        return [
            {"ts": "2026-12-03T00:18:00.000Z", "event": "start", "run_id": "g1", "agent": "gemini", "pid": 100,
             "role": "plan", "cwd": "/fake", "task": "出方案", "log": str(log)},
            {"ts": "2026-12-03T00:19:10.000Z", "event": "end", "run_id": "g1", "agent": "gemini", "pid": 100,
             "exit_code": 0, "duration_ms": 70000, "usage": None},
        ]

    def test_gemini_reply_comes_from_its_log_next_to_events(self):
        log = self.events.parent / "agy-g1.md"
        log.write_text("# 方案\n\n结论：先做桌宠气泡。其余以后再说。", encoding="utf-8")
        write_rows(self.events, self.event_rows(log))
        say = self.collector().snapshot(NOW)["agents"]["gemini"]["say"]
        self.assertEqual(say, {"at": "2026-12-03T00:19:10.000Z", "text": "结论：先做桌宠气泡。"})

    def test_gemini_log_outside_the_log_folder_is_not_read(self):
        outside = self.directory / "elsewhere"
        outside.mkdir()
        log = outside / "secret.md"
        log.write_text("不该被读出来。", encoding="utf-8")
        write_rows(self.events, self.event_rows(log))
        self.assertIsNone(self.collector().snapshot(NOW)["agents"]["gemini"]["say"])
        link = self.events.parent / "link.md"
        os.symlink(log, link)
        write_rows(self.events, self.event_rows(link))
        self.assertIsNone(self.collector().snapshot(NOW)["agents"]["gemini"]["say"])
        loop = self.events.parent / "loop.md"
        os.symlink(loop, loop)
        write_rows(self.events, self.event_rows(loop))
        self.assertIsNone(self.collector().snapshot(NOW)["agents"]["gemini"]["say"])

    def test_gemini_keeps_previous_reply_while_newest_log_is_missing_then_picks_it_up(self):
        old = self.events.parent / "agy-old.md"
        old.write_text("上一句。", encoding="utf-8")
        new = self.events.parent / "agy-new.md"
        rows = self.event_rows(old)
        rows += [dict(rows[0], run_id="g2", ts="2026-12-03T00:19:20.000Z", log=str(new)),
                 dict(rows[1], run_id="g2", ts="2026-12-03T00:19:40.000Z")]
        write_rows(self.events, rows)
        collector = self.collector()
        self.assertEqual(collector.snapshot(NOW)["agents"]["gemini"]["say"]["text"], "上一句。")
        new.write_text("新的一句。", encoding="utf-8")
        self.assertEqual(collector.snapshot(NOW)["agents"]["gemini"]["say"]["text"], "新的一句。")


if __name__ == "__main__":
    unittest.main()
