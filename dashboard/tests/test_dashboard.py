import errno
import http.client
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch


DASHBOARD = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures"
sys.path.insert(0, str(DASHBOARD))
from collector import Collector, JsonlFile
from server import DashboardHandler, DashboardServer


NOW = datetime(2026, 12, 3, 0, 21, tzinfo=timezone.utc)
ZERO_USAGE = {"tokens": 0, "cache_read": 0, "calls": 0}


def set_mtime(path, at):
    os.utime(path, (at.timestamp(), at.timestamp()))


def append(path, content):
    with path.open("ab") as stream:
        stream.write(content)
    set_mtime(path, NOW - timedelta(seconds=5))


class FixtureTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory(dir=FIXTURES)))
        self.alive = {102}
        self.set_sources(self.directory)

    def set_sources(self, directory):
        self.events = directory / "events.jsonl"
        self.claude = directory / "claude"
        self.codex = directory / "codex"
        self.enterContext(patch.dict(os.environ, {
            "AIDASH_EVENTS": str(self.events),
            "AIDASH_TODOS": str(self.directory / "todos.json"),
            "AIDASH_CLAUDE_DIR": str(self.claude),
            "AIDASH_CODEX_DIR": str(self.codex),
            "AIDASH_AGY": "",
            "AIDASH_CLAUDE_USAGE": "off",
        }))

    def copy_sources(self, source=FIXTURES):
        shutil.copyfile(source / "events.jsonl", self.events)
        for name in ("claude", "codex"):
            destination = self.directory / name
            shutil.copytree(source / name, destination)
            for path in destination.rglob("*.jsonl"):
                set_mtime(path, NOW - timedelta(seconds=5))

    def collector(self, local_timezone=timezone.utc):
        return Collector(pid_alive=self.alive.__contains__, local_timezone=local_timezone)


class CollectorTests(FixtureTest):
    def test_claude_deduplicates_and_includes_subagents_in_usage_only(self):
        self.copy_sources()
        snapshot = self.collector().snapshot(NOW)
        self.assertEqual(snapshot["errors"], [])
        claude = snapshot["agents"]["claude"]
        task = json.loads((self.claude / "project/work.jsonl").read_bytes().splitlines()[0])["lastPrompt"]
        self.assertEqual(claude, {
            "state": "work", "task": task[:40], "detail": "", "running": 1, "say": None,
            "model": "claude-opus-5-5", "last_active": "2026-12-03T00:20:00.000Z",
            "today": {"tokens": 67, "cache_read": 64, "calls": 3}, "quota": None, "quota_note": None,
        })

    def test_claude_work_wait_and_rest_expire_at_exact_thresholds(self):
        self.copy_sources()
        collector = self.collector()
        cases = (
            (NOW, "work", 1),
            (NOW + timedelta(minutes=7), "wait", 0),
            (NOW + timedelta(minutes=29), "rest", 0),
        )
        for now, state, running in cases:
            with self.subTest(state=state):
                claude = collector.snapshot(now)["agents"]["claude"]
                self.assertEqual((claude["state"], claude["running"]), (state, running))
                if state == "wait":
                    self.assertEqual(claude["task"], "等待确认")
                elif state == "rest":
                    self.assertIsNone(claude["task"])

    def test_claude_user_text_and_tool_result_set_work(self):
        project = self.claude / "project"
        project.mkdir(parents=True)
        path = project / "user.jsonl"
        collector = self.collector()
        lines = (FIXTURES / "claude-user.jsonl").read_bytes().splitlines(keepends=True)
        for line, state in zip(lines, ("work", "work", "work")):
            with self.subTest(line=line):
                append(path, line)
                self.assertEqual(collector.snapshot(NOW)["agents"]["claude"]["state"], state)

    def test_claude_unfinished_reply_is_work_and_end_turn_is_wait(self):
        project = self.claude / "project"
        project.mkdir(parents=True)
        path = project / "partial.jsonl"
        collector = self.collector()
        for reason, state in ((None, "work"), ("tool_use", "work"), ("end_turn", "wait")):
            with self.subTest(reason=reason):
                row = {"type": "assistant", "timestamp": "2026-12-03T00:20:20.000Z",
                       "message": {"id": f"m-{reason}", "stop_reason": reason,
                                   "usage": {"input_tokens": 1, "output_tokens": 1}}}
                append(path, (json.dumps(row) + "\n").encode())
                self.assertEqual(collector.snapshot(NOW)["agents"]["claude"]["state"], state)

    def test_claude_reads_appends_only_and_waits_for_a_complete_utf8_line(self):
        self.copy_sources()
        collector = self.collector()
        path = self.claude / "project/work.jsonl"
        line = (FIXTURES / "claude-append.jsonl").read_bytes()
        split = line.index("中".encode()) + 1
        original_consume = JsonlFile.consume
        with patch.object(JsonlFile, "consume", autospec=True, side_effect=original_consume) as consume:
            first = collector.snapshot(NOW)["agents"]["claude"]
            self.assertEqual(first["today"]["calls"], 3)
            consume.reset_mock()

            append(path, line[:split])
            partial = collector.snapshot(NOW)
            self.assertEqual(partial["agents"]["claude"], first)
            self.assertEqual(partial["errors"], [])
            consume.assert_not_called()

            append(path, line[split:])
            claude = collector.snapshot(NOW)["agents"]["claude"]
            self.assertEqual(claude["today"], {"tokens": 76, "cache_read": 70, "calls": 4})
            self.assertEqual(claude["model"], "中文模型")
            consume.assert_called_once()
            consume.reset_mock()

            self.assertEqual(collector.snapshot(NOW)["agents"]["claude"], claude)
            consume.assert_not_called()

            path.write_bytes(line)
            set_mtime(path, NOW - timedelta(seconds=5))
            claude = collector.snapshot(NOW)["agents"]["claude"]
            self.assertEqual(claude["today"], {"tokens": 40, "cache_read": 30, "calls": 3})
            consume.assert_called_once()

    def test_codex_sums_last_totals_and_uses_latest_quota_with_null_info(self):
        self.copy_sources()
        snapshot = self.collector().snapshot(NOW)
        self.assertEqual(snapshot["errors"], [])
        codex = snapshot["agents"]["codex"]
        self.assertEqual(codex["today"], {"tokens": 252, "cache_read": 100, "calls": 2})
        self.assertEqual((codex["state"], codex["running"], codex["task"]),
                         ("work", 1, "Codex 桌面版在干活"))
        self.assertEqual(codex["quota"], {
            "plan": "plus",
            # 5 小时窗口在 00:00 已重置，那是上一轮的旧数：显示未知，不再冒充当前用量
            "primary": None,
            "secondary": {"used_percent": 4.0, "window_minutes": 10080, "resets_at": "2026-12-08T00:00:00.000Z"},
        })
        run = next(run for run in snapshot["feed"] if run["run_id"] == "codex-ok")
        self.assertEqual(run["tokens"], 92)

    def test_codex_quota_fully_reset_says_why(self):
        self.copy_sources()
        codex = self.collector().snapshot(NOW)["agents"]["codex"]
        self.assertIsNone(codex["quota_note"])
        later = datetime(2026, 12, 8, 0, 0, 1, tzinfo=timezone.utc)
        codex = self.collector().snapshot(later)["agents"]["codex"]
        self.assertIsNone(codex["quota"])
        self.assertIn("下次用 Codex 后更新", codex["quota_note"])

    def test_codex_work_expires_or_ends_when_task_complete_is_appended(self):
        self.copy_sources()
        path = self.codex / "2026/12/03/rollout-desktop.jsonl"
        collector = self.collector()
        self.assertEqual(collector.snapshot(NOW)["agents"]["codex"]["state"], "work")
        set_mtime(path, NOW - timedelta(minutes=2))
        self.assertEqual(collector.snapshot(NOW)["agents"]["codex"]["state"], "done")
        append(path, b'{"timestamp":"2026-12-03T00:20:55Z","type":"event_msg",'
                     b'"payload":{"type":"task_complete"}}\n')
        self.assertEqual(collector.snapshot(NOW)["agents"]["codex"]["state"], "done")
        self.assertEqual(collector.snapshot(NOW + timedelta(minutes=2))["agents"]["codex"]["state"], "rest")

    def test_events_merge_start_and_end_and_distinguish_pid_states(self):
        shutil.copyfile(FIXTURES / "events.jsonl", self.events)
        snapshot = self.collector().snapshot(NOW)
        self.assertEqual(snapshot["errors"], [])
        gemini = snapshot["agents"]["gemini"]
        self.assertEqual((gemini["state"], gemini["running"], gemini["task"]),
                         ("work", 1, "运行中的任务"))
        self.assertEqual(gemini["today"], {"tokens": 70, "cache_read": 75, "calls": 3})
        feed = snapshot["feed"]
        self.assertEqual([run["run_id"] for run in feed], ["gem-live", "gem-interrupted", "codex-ok", "gem-ok"])
        self.assertEqual([run["status"] for run in feed], ["running", "interrupted", "ok", "ok"])
        self.assertEqual(feed[-1], {
            "run_id": "gem-ok", "agent": "gemini", "task": "已完成的任务", "role": "plan",
            "started": "2026-12-03T00:18:00.000Z", "ended": "2026-12-03T00:19:10.000Z",
            "status": "ok", "duration_ms": 70000, "tokens": 70,
        })
        self.assertIsNone(feed[1]["ended"])
        self.assertIsNone(feed[2]["tokens"])
        self.assertEqual(snapshot["agents"]["codex"]["state"], "done")

    def test_gemini_end_with_no_reported_usage_still_finishes_the_run(self):
        shutil.copyfile(FIXTURES / "events.jsonl", self.events)
        append(self.events, b'{"ts":"2026-12-03T00:20:55Z","event":"end","run_id":"gem-live",'
                            b'"agent":"gemini","pid":102,"exit_code":1,"duration_ms":55000,"usage":null}\n')
        snapshot = self.collector().snapshot(NOW)
        self.assertEqual(snapshot["errors"], [])
        self.assertEqual(snapshot["agents"]["gemini"]["today"]["tokens"], 70)
        self.assertEqual(snapshot["feed"][0]["status"], "fail")
        self.assertIsNone(snapshot["feed"][0]["tokens"])

    def test_event_interrupt_is_recent_if_the_service_saw_the_run_live(self):
        shutil.copyfile(FIXTURES / "events.jsonl", self.events)
        collector = self.collector()
        late = NOW + timedelta(minutes=5)
        self.assertEqual(collector.snapshot(late)["agents"]["gemini"]["state"], "work")
        self.alive.clear()
        self.assertEqual(collector.snapshot(late)["agents"]["gemini"]["state"], "err")
        self.assertEqual(collector.snapshot(late + timedelta(minutes=2))["agents"]["gemini"]["state"], "rest")

    def test_feed_keeps_only_the_newest_thirty_dispatches(self):
        record = json.loads((FIXTURES / "events.jsonl").read_bytes().splitlines()[0])
        rows = []
        for seconds in reversed(range(1, 36)):
            at = NOW - timedelta(seconds=seconds)
            rows.append(json.dumps(dict(record, run_id=str(seconds), ts=at.isoformat().replace("+00:00", "Z"))))
        self.events.write_text("\n".join(rows) + "\n", encoding="utf-8")
        snapshot = self.collector().snapshot(NOW)
        self.assertEqual([run["run_id"] for run in snapshot["feed"]], [str(i) for i in range(1, 31)])
        self.assertEqual(snapshot["agents"]["gemini"]["today"]["calls"], 35)

    def test_errors_in_rows_and_files_do_not_discard_good_data(self):
        self.copy_sources()
        good_events = self.events.read_bytes()
        self.events.write_bytes((FIXTURES / "bad-events.jsonl").read_bytes() + good_events)
        path = self.claude / "project/work.jsonl"
        append(path, b"\xff\n" + (FIXTURES / "claude-append.jsonl").read_bytes())
        (self.codex / "2026/12/03/rollout-not-a-file.jsonl").mkdir()
        snapshot = self.collector().snapshot(NOW)
        self.assertEqual(len(snapshot["errors"]), 4)
        for agent in ("claude", "gemini", "codex"):
            self.assertEqual(snapshot["agents"][agent]["state"], "err")
            self.assertTrue(snapshot["agents"][agent]["detail"])
        self.assertTrue(any("events.jsonl:2" in error and "run_id" in error for error in snapshot["errors"]))
        self.assertEqual(snapshot["agents"]["claude"]["today"]["calls"], 4)
        self.assertEqual(snapshot["agents"]["codex"]["today"]["tokens"], 252)
        self.assertEqual(len(snapshot["feed"]), 4)

    def test_errors_with_known_agent_do_not_change_other_agents_state(self):
        shutil.copyfile(FIXTURES / "events.jsonl", self.events)
        known_bad = (FIXTURES / "bad-events.jsonl").read_bytes().splitlines(keepends=True)[1]
        append(self.events, known_bad)
        collector = self.collector()
        snapshot = collector.snapshot(NOW)
        self.assertEqual(len(snapshot["errors"]), 1)
        self.assertEqual(snapshot["agents"]["codex"]["state"], "err")
        self.assertEqual(snapshot["agents"]["gemini"]["state"], "work")
        self.events.write_bytes((FIXTURES / "events.jsonl").read_bytes())
        self.assertEqual(collector.snapshot(NOW)["errors"], [])

    def test_today_uses_local_midnight_for_all_three_agents(self):
        self.copy_sources(FIXTURES / "boundary")
        set_mtime(self.claude / "project/old-mtime.jsonl", NOW - timedelta(days=1))
        collector = self.collector(timezone(timedelta(hours=2)))
        snapshot = collector.snapshot(NOW)
        self.assertEqual(snapshot["errors"], [])
        self.assertEqual(snapshot["agents"]["claude"]["today"], {"tokens": 9, "cache_read": 6, "calls": 1})
        self.assertEqual(snapshot["agents"]["codex"]["today"], {"tokens": 370, "cache_read": 100, "calls": 1})
        self.assertEqual(snapshot["agents"]["gemini"]["today"], {"tokens": 25, "cache_read": 12, "calls": 1})
        self.assertEqual(len(snapshot["feed"]), 2)
        tomorrow = collector.snapshot(NOW + timedelta(days=1))
        for agent in tomorrow["agents"].values():
            self.assertEqual(agent["today"], ZERO_USAGE)

    def test_missing_sources_are_empty(self):
        snapshot = self.collector().snapshot(NOW)
        self.assertEqual(snapshot["errors"], [])
        self.assertEqual(snapshot["feed"], [])
        for agent in snapshot["agents"].values():
            self.assertEqual(agent["state"], "rest")
            self.assertEqual(agent["today"], ZERO_USAGE)


class SocketPairConnection(http.client.HTTPConnection):
    def __init__(self, server):
        self.server = server
        super().__init__(*server.server_address, timeout=4)

    def connect(self):
        self.sock, peer = socket.socketpair()
        self.sock.settimeout(self.timeout)
        self.server.process_request(peer, self.server.server_address)


class ServerTests(FixtureTest):
    def setUp(self):
        super().setUp()
        self.copy_sources()
        static = self.directory / "static"
        shutil.copytree(FIXTURES / "static", static)
        (static / "outside.jsonl").symlink_to(self.events)
        collector = self.collector()
        started = time.monotonic()
        collect = collector.snapshot

        def snapshot():
            return collect(NOW + timedelta(seconds=time.monotonic() - started))

        self.enterContext(patch.object(collector, "snapshot", side_effect=snapshot))
        try:
            self.server = DashboardServer(0, collector=collector, static_dir=static)
        except PermissionError as exc:
            if exc.errno not in (errno.EPERM, errno.EACCES):
                raise
            # Some test sandboxes forbid binding even a loopback socket.
            with patch.object(DashboardServer, "server_bind"), patch.object(DashboardServer, "server_activate"):
                self.server = DashboardServer(0, collector=collector, static_dir=static)
            self.socket_pair = True
        else:
            self.socket_pair = False
        self.addCleanup(self.server.server_close)
        if not self.socket_pair:
            worker = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02})
            worker.start()
            self.addCleanup(worker.join)
            self.addCleanup(self.server.shutdown)
        self.host, self.port = self.server.server_address

    def request(self, path, headers=None, method="GET", body=None):
        if self.socket_pair:
            connection = SocketPairConnection(self.server)
        else:
            connection = http.client.HTTPConnection(self.host, self.port, timeout=4)
        self.addCleanup(connection.close)
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        self.addCleanup(response.close)
        self.assertEqual(response.getheader("Cache-Control"), "no-store")
        return response

    def test_snapshot_static_types_and_missing_index(self):
        self.assertEqual(self.host, "127.0.0.1")
        if not self.socket_pair:
            self.assertGreater(self.port, 0)
        with self.request("/api/snapshot") as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader("Content-Type"), "application/json; charset=utf-8")
            snapshot = json.load(response)
        self.assertEqual(set(snapshot), {"now", "agents", "feed", "errors"})
        self.assertEqual(set(snapshot["agents"]), {"claude", "gemini", "codex"})
        self.assertEqual(snapshot["agents"]["gemini"]["today"]["calls"], 3)
        with self.request("/") as response:
            self.assertEqual(response.status, 404)
        with self.request("/example.css") as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader("Content-Type"), "text/css")
            self.assertEqual(response.read(), (FIXTURES / "static/example.css").read_bytes())

    def test_todos_read_and_change_only_with_the_custom_header(self):
        with self.request("/api/todos") as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(json.load(response)["items"], [])
        body = json.dumps({"action": "add", "text": "写周报"}).encode()
        ok = {"X-AI-Trio": "1", "Content-Type": "application/json"}
        # 普通网页能发的表单请求（没有自定义头、不是 JSON）一律拒绝
        for headers in ({"Content-Type": "application/json"}, {"X-AI-Trio": "1", "Content-Type": "text/plain"},
                        {**ok, "Host": "evil.example"}):
            with self.subTest(headers=headers), self.request("/api/todos", headers, "POST", body) as response:
                self.assertIn(response.status, (403, 415))
        with self.request("/api/todos", ok, "POST", body) as response:
            self.assertEqual(response.status, 200)
            items = json.load(response)["items"]
        self.assertEqual([(i["text"], i["done"], i["source"]) for i in items], [("写周报", False, "me")])
        with self.request("/api/todos", ok, "POST", json.dumps({"action": "toggle", "id": "nope"}).encode()) as response:
            self.assertEqual(response.status, 404)
        with self.request("/api/todos", ok, "POST", json.dumps({"action": "add", "text": "  "}).encode()) as response:
            self.assertEqual(response.status, 400)

    def test_other_host_names_are_refused(self):
        # 外部网站把自己的域名解析到 127.0.0.1（DNS 重绑定）时读不到数据
        for host in ("evil.example:%d" % self.port, "127.0.0.1.evil.example", "evil.example"):
            with self.subTest(host=host), self.request("/api/snapshot", {"Host": host}) as response:
                self.assertEqual(response.status, 403)
        with self.request("/api/snapshot", {"Host": "localhost:%d" % self.port}) as response:
            self.assertEqual(response.status, 200)

    def test_default_port_80_accepts_host_without_port(self):
        handler = DashboardHandler.__new__(DashboardHandler)
        handler.server = type("S", (), {"server_address": ("127.0.0.1", 80)})()
        for host, ok in (("127.0.0.1", True), ("localhost:80", True), ("evil.example", False)):
            handler.headers = {"Host": host}
            self.assertEqual(handler.host_allowed(), ok, host)
        handler.server.server_address = ("127.0.0.1", 8765)
        handler.headers = {"Host": "127.0.0.1"}
        self.assertFalse(handler.host_allowed())

    def test_static_paths_cannot_escape_dashboard(self):
        for path in ("/../events.jsonl", "/%2e%2e/events.jsonl", "/../", "/outside.jsonl"):
            with self.subTest(path=path), self.request(path) as response:
                self.assertEqual(response.status, 403)

    def read_event(self, response):
        line = response.readline()
        self.assertTrue(line.startswith(b"data: "), line)
        self.assertEqual(response.readline(), b"\n")
        return json.loads(line[len(b"data: "):])

    def test_sse_sends_initial_snapshot_and_updates_after_change(self):
        with self.request("/api/stream") as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader("Content-Type"), "text/event-stream; charset=utf-8")
            first = self.read_event(response)
            self.assertEqual(first["agents"]["gemini"]["state"], "work")
            append(self.events, b'{"ts":"2026-12-03T00:20:55Z","event":"end","run_id":"gem-live",'
                                b'"agent":"gemini","pid":102,"exit_code":1,"duration_ms":55000,'
                                b'"usage":{"input_tokens":15,"output_tokens":2,"cache_read_tokens":5}}\n')
            second = self.read_event(response)
            self.assertEqual(second["agents"]["gemini"]["today"]["tokens"], 87)
            self.assertEqual(second["agents"]["gemini"]["state"], "err")
            self.assertEqual(second["feed"][0]["status"], "fail")

    def test_sse_keeps_connection_alive_without_resending_now_only_changes(self):
        with patch.object(DashboardHandler, "ping_interval", 1.25), self.request("/api/stream") as response:
            first = self.read_event(response)
            self.assertEqual(response.readline(), b": ping\n")
            self.assertEqual(response.readline(), b"\n")
            with self.request("/api/snapshot") as latest:
                self.assertNotEqual(json.load(latest)["now"], first["now"])
