import fcntl
import io
import json
import os
import stat
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import todos  # noqa: E402
from server import DashboardHandler  # noqa: E402
from todos import TodoStore, parse_plan, recent_projects  # noqa: E402

UTC = timezone.utc
NOW = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)
PROJECT = {"key": "claude:abc", "name": "官网", "cwd": "/Users/x/site",
           "agents": ["claude"], "last": "改首页", "last_active": NOW}


def write_jsonl(path, rows, mtime=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    if mtime:
        os.utime(path, (mtime.timestamp(), mtime.timestamp()))


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.dir / "state" / "todos.json"

    def store(self, **kw):
        kw.setdefault("projects", lambda now: [])
        return TodoStore(self.path, now=lambda: NOW, **kw)

    def test_add_toggle_delete_persist_and_private(self):
        s = self.store()
        s.handle({"action": "add", "text": "  写   周报 "})
        item = s.view()["items"][0]
        self.assertEqual((item["text"], item["done"], item["source"]), ("写 周报", False, "me"))
        s.handle({"action": "toggle", "id": item["id"]})
        self.assertTrue(self.store().view()["items"][0]["done"])  # 重新打开还在
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.path.parent.stat().st_mode), 0o700)
        s.handle({"action": "add", "text": "第二件"})
        s.handle({"action": "clear_done"})
        self.assertEqual([i["text"] for i in s.view()["items"]], ["第二件"])
        s.handle({"action": "delete", "id": s.view()["items"][0]["id"]})
        self.assertEqual(s.view()["items"], [])
        with self.assertRaises(ValueError):
            s.handle({"action": "add", "text": ""})
        with self.assertRaises(KeyError):
            s.handle({"action": "toggle", "id": "missing"})
        with self.assertRaises(ValueError):
            s.handle({"action": "rm -rf"})

    def test_broken_file_is_kept_aside_not_overwritten(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{坏了", encoding="utf-8")
        s = self.store()
        self.assertEqual(s.view()["items"], [])
        kept = list(self.path.parent.glob("todos.json.bad-*"))
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0].read_text(encoding="utf-8"), "{坏了")

    def test_invalid_file_structure_is_backed_up(self):
        item = {"id": "a", "text": "任务", "done": False, "source": "me",
                "project": None, "created": "2026-12-15T10:00:00Z"}
        invalid = [[], {}, {"items": {}}, {"items": [None]}, {"items": [], "summaries": []},
                   {"items": [], "plan_at": False},
                   {"items": [], "summaries": {"k": {"summary": [], "at": None}}}]
        invalid.extend({"items": [dict(item, **{field: value})]} for field, value in {
            "id": 1, "text": [], "done": 1, "source": False, "project": {},
            "created": 0, "done_at": True,
        }.items())
        self.path.parent.mkdir(parents=True)
        for data in invalid:
            with self.subTest(data=data):
                raw = json.dumps(data)
                self.path.write_text(raw, encoding="utf-8")
                self.assertEqual(self.store().view()["items"], [])
                self.assertFalse(self.path.exists())
                self.assertIn(raw, [p.read_text(encoding="utf-8")
                                    for p in self.path.parent.glob("todos.json.bad-*")])

    def test_two_stores_keep_alternating_additions(self):
        a, b = self.store(), self.store()
        a.add("第一条")
        b.add("第二条")
        a.add("第三条")
        self.assertEqual([i["text"] for i in self.store().view()["items"]],
                         ["第一条", "第二条", "第三条"])

    def test_edit_holds_file_lock_through_atomic_replace(self):
        s = self.store()
        lock_path = self.path.with_name(self.path.name + ".lock")
        replace = os.replace
        read_text = Path.read_text

        def assert_locked():
            with lock_path.open("rb+") as competitor:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(competitor, fcntl.LOCK_EX | fcntl.LOCK_NB)

        def read(path, *args, **kwargs):
            if path == self.path:
                assert_locked()
            return read_text(path, *args, **kwargs)

        def save(source, dest):
            assert_locked()
            replace(source, dest)

        with patch.object(Path, "read_text", read), patch.object(todos.os, "replace", save):
            s.add("任务")
        with lock_path.open("rb+") as competitor:
            fcntl.flock(competitor, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_failed_writes_keep_memory_and_file(self):
        s = self.store(projects=lambda now: [PROJECT], ask=lambda prompt: json.dumps({
            "projects": [{"key": PROJECT["key"], "summary": "首页好了", "tasks": ["上线"]}],
        }))
        s.add("已完成")
        item_id = s.view()["items"][0]["id"]
        s.toggle(item_id)
        s.add("待完成")
        before = s.view()
        raw = self.path.read_bytes()
        operations = [lambda: s.add("新任务"), lambda: s.toggle(item_id),
                      lambda: s.delete(item_id), s.clear_done, s.plan]
        for operation in operations:
            with self.subTest(operation=operation), patch.object(todos, "git_log", return_value=[]), \
                    patch.object(todos.os, "replace", side_effect=OSError("写盘失败")):
                if operation == s.plan:
                    operation()
                    self.assertIn("写盘失败", s.view()["plan_error"])
                else:
                    with self.assertRaisesRegex(OSError, "写盘失败"):
                        operation()
                self.assertEqual(dict(s.view(), plan_error=None), before)
                self.assertEqual(self.path.read_bytes(), raw)
                self.assertEqual(list(self.path.parent.glob(".todos-*")), [])

    def test_failed_write_restores_file_if_it_became_invalid(self):
        s = self.store()
        s.add("已有任务")
        before = s.view()
        self.path.write_bytes(b"[]")
        with patch.object(todos.os, "replace", side_effect=OSError("写盘失败")):
            with self.assertRaisesRegex(OSError, "写盘失败"):
                s.add("新任务")
        self.assertEqual(s.view(), before)
        self.assertEqual(self.path.read_bytes(), b"[]")
        s.add("新任务")
        self.assertEqual([i["text"] for i in s.view()["items"]], ["新任务"])
        self.assertEqual(next(self.path.parent.glob("todos.json.bad-*")).read_bytes(), b"[]")

    def test_post_reports_validation_and_write_errors(self):
        s = self.store()

        def post(text):
            body = json.dumps({"action": "add", "text": text}, ensure_ascii=False).encode()
            handler = DashboardHandler.__new__(DashboardHandler)
            handler.server = SimpleNamespace(todos=s, server_address=("127.0.0.1", 8765))
            handler.path = "/api/todos"
            handler.headers = {"Host": "127.0.0.1:8765", "X-AI-Trio": "1",
                               "Content-Type": "application/json", "Content-Length": str(len(body))}
            handler.rfile = io.BytesIO(body)
            handler.send_bytes = Mock()
            handler.do_POST()
            handler.send_bytes.assert_called_once()
            payload, _, status = handler.send_bytes.call_args.args
            return status, json.loads(payload)

        self.assertEqual(post("写" * todos.MAX_TEXT)[0], 200)
        self.assertEqual(post("写" * (todos.MAX_TEXT + 1)),
                         (400, {"error": "任务不能超过 200 字"}))
        self.assertEqual(post(" \t\n "), (400, {"error": "任务不能为空"}))
        with patch.object(todos.os, "replace", side_effect=OSError("写盘失败")):
            self.assertEqual(post("新任务"), (500, {"error": "待办清单保存失败"}))
        self.assertEqual(len(s.view()["items"]), 1)

    def test_plan_adds_ai_tasks_and_summaries_without_duplicates(self):
        prompts = []

        def ask(prompt):
            prompts.append(prompt)
            if len(prompts) == 1:
                self.store().add("补测试")  # 模型应答期间，另一个实例新增了同名待办
            return '好的：\n{"projects": [{"key": "claude:abc", "summary": "首页改完了", "tasks": ["上线首页", "写周报", "补测试"]},' \
                   ' {"key": "别的", "summary": "x", "tasks": ["不该加"]}]}'

        s = self.store(projects=lambda now: [PROJECT], ask=ask)
        s.handle({"action": "add", "text": "写周报"})
        s.add("上线首页")
        s.toggle(s.view()["items"][-1]["id"])
        with patch.object(todos, "git_log", return_value=[]):
            s.plan()
            s.plan()  # 再规划一次不会重复加
        v = s.view()
        self.assertNotIn("写周报", prompts[0])
        self.assertNotIn("还没做完的待办", prompts[0])
        self.assertIn("改首页", prompts[0])
        self.assertEqual([(i["text"], i["source"], i["project"], i["done"]) for i in v["items"]],
                         [("写周报", "me", None, False), ("上线首页", "me", None, True),
                          ("补测试", "me", None, False)])  # 做完的同名任务也不再加
        self.assertEqual(v["projects"][0]["summary"], "首页改完了")
        self.assertIsNone(v["plan_error"])
        self.assertFalse(v["planning"])

    def test_file_missing_done_field_reads_as_not_done(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({"items": [{"id": "a", "text": "手改的"}]}), encoding="utf-8")
        self.assertIs(self.store().view()["items"][0]["done"], False)

    def test_only_known_internal_tags_are_dropped(self):
        self.assertTrue(todos.internal("<command-name>/clear</command-name>"))
        self.assertTrue(todos.internal("  <system-reminder>x"))
        self.assertFalse(todos.internal("<header> 里的按钮改成蓝色"))
        row = {"type": "user", "message": {"content": "<header> 里的按钮改成蓝色"}}
        self.assertEqual(todos.user_text(row), "<header> 里的按钮改成蓝色")

    def test_plan_failure_is_shown_and_can_retry(self):
        s = self.store(projects=lambda now: [], ask=lambda p: self.fail("没项目不该问"))
        self.assertTrue(s.start_plan())
        for _ in range(100):
            if not s.view()["planning"]:
                break
            time.sleep(0.02)
        self.assertIn("没有", s.view()["plan_error"])
        project = {"key": "k", "name": "n", "cwd": "/nope", "agents": ["codex"], "last": "", "last_active": NOW}
        s = self.store(projects=lambda now: [project], ask=lambda p: "没有 JSON")
        s.plan()
        self.assertTrue(s.view()["plan_error"])
        self.assertFalse(s.view()["planning"])

    def test_parse_plan_limits_tasks(self):
        r = parse_plan('{"projects":[{"key":"a","summary":"s","tasks":["1","2","3","4"," "]},{"tasks":["x"]}]}')
        self.assertEqual(r, [{"key": "a", "summary": "s", "tasks": ["1", "2", "3"]}])


class RecentProjectsTests(unittest.TestCase):
    def test_dispatch_normalizes_times_and_skips_bad_rows(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        events = directory / "events.jsonl"
        common = {"event": "start", "agent": "codex", "cwd": "/Users/x/api"}
        write_jsonl(events, [
            dict(common, ts="2026-12-15T11:00:00+02:00", task="较早"),
            dict(common, ts="2026-12-15T09:30:00", task="较晚"),
            dict(common, ts="坏时间", task="不应显示"),
        ])
        projects = recent_projects(NOW, claude_root=directory / "claude", events_path=events)
        self.assertEqual([(p["last"], p["last_active"], p["last_active"].tzinfo) for p in projects],
                         [("较晚", NOW - timedelta(minutes=30), UTC)])

    def test_claude_normalizes_times_and_skips_bad_rows(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        user = {"type": "user", "cwd": "/Users/x/site"}
        write_jsonl(directory / "project" / "site.jsonl", [
            dict(user, timestamp="2026-12-15T11:00:00+02:00", message={"content": "较早"}),
            dict(user, timestamp="2026-12-15T09:10:00", message={"content": "正常需求"}),
            dict(user, timestamp="坏时间", message={"content": "不应显示"}),
        ], NOW)
        [project] = todos.claude_sessions(directory, NOW - timedelta(days=1))
        self.assertEqual(project["last"], "正常需求")
        self.assertEqual(project["last_active"], NOW - timedelta(minutes=50))
        self.assertIs(project["last_active"].tzinfo, UTC)

    def test_claude_falls_back_to_real_user_text_and_directory(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name, content, expected in [
            ("site", "修首页", "修首页"),
            ("api", [{"type": "text", "text": "修接口"}, {"type": "text", "text": "<system-reminder>内部提示"},
                     {"type": "text", "text": "补测试"}], "修接口 补测试"),
        ]:
            with self.subTest(name=name):
                path = directory / "project" / f"{name}.jsonl"
                user = {"type": "user", "cwd": f"/Users/x/{name}"}
                write_jsonl(path, [
                    dict(user, timestamp="2026-12-15T09:05:00Z", message={"content": "较早的需求"}),
                    {"type": "last-prompt", "lastPrompt": "较早的需求"},
                    dict(user, timestamp="2026-12-15T09:10:00Z", message={"content": content}),
                    dict(user, timestamp="2026-12-15T09:20:00Z",
                         message={"content": [{"type": "tool_result", "content": "工具返回"}]}),
                    dict(user, timestamp="2026-12-15T09:25:00Z", message={"content": " <system-reminder>内部提示"}),
                    {"type": "last-prompt", "leafUuid": "abc"},
                ], NOW)
                projects = {p["name"]: p for p in todos.claude_sessions(directory, NOW - timedelta(days=1))}
                self.assertEqual(projects[name]["last"], expected)
                self.assertEqual(projects[name]["last_active"], NOW - timedelta(minutes=35))
                self.assertIs(projects[name]["last_active"].tzinfo, UTC)

    def test_claude_sessions_and_dispatches_newest_first(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            claude = d / "claude"
            write_jsonl(claude / "-proj" / "s1.jsonl", [
                {"type": "user", "cwd": "/Users/x/site", "message": {"content": "hi"}, "timestamp": "2026-12-15T09:50:00Z"},
                {"type": "custom-title", "customTitle": "官网改版"},
                {"type": "last-prompt", "lastPrompt": "把首页 改成  深色"},
            ], NOW - timedelta(minutes=1))
            write_jsonl(claude / "-tmp" / "s2.jsonl", [  # 临时目录里的试验会话不算
                {"type": "user", "cwd": "/private/tmp/probe"}, {"type": "custom-title", "customTitle": "试验"}],
                NOW - timedelta(minutes=5))
            write_jsonl(claude / "-old" / "s3.jsonl", [  # 太久以前的不算
                {"type": "user", "cwd": "/Users/x/old"}, {"type": "custom-title", "customTitle": "旧"}],
                NOW - timedelta(days=30))
            events = d / "events.jsonl"
            write_jsonl(events, [
                {"ts": "2026-12-15T09:30:00Z", "event": "start", "agent": "codex", "cwd": "/Users/x/api", "task": "修登录"},
                {"ts": "2026-12-15T09:40:00Z", "event": "start", "agent": "gemini", "cwd": "/Users/x/api", "task": "查日志"},
                {"ts": "2026-12-15T09:41:00Z", "event": "end", "agent": "gemini"},
            ])
            got = recent_projects(NOW, claude_root=claude, events_path=events)
        # 会话按记录里的时间排（09:50），不按文件修改时间（09:59，桌面版改写标题时会动它）
        self.assertEqual([(p["name"], p["last"], p["agents"]) for p in got], [
            ("官网改版", "把首页 改成 深色", ["claude"]),
            ("api", "查日志", ["codex", "gemini"]),
        ])

    def test_reads_only_the_end_of_big_session_files(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "big.jsonl"
            path.write_text(json.dumps({"customTitle": "开头"}) + "\n" + "x" * 2_000_000 + "\n"
                            + json.dumps({"type": "custom-title", "customTitle": "结尾"}) + "\n")
            rows = list(todos.tail_lines(path))
        self.assertEqual(rows, [{"type": "custom-title", "customTitle": "结尾"}])


if __name__ == "__main__":
    unittest.main()
