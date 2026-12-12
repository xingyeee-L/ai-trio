import json
import os
import sys
import tempfile
import time
import unittest
import unittest.mock
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import urllib.error
from quota import ClaudeQuota, GeminiQuota, parse_agy_usage, parse_claude_usage, read_statusline_limits  # noqa: E402

# 测试不碰真实的状态栏缓存
os.environ["AIDASH_CLAUDE_LIMITS"] = os.path.join(tempfile.gettempdir(), "aidash-test-no-such-limits.json")

UTC = timezone.utc
NOW = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)

AGY = {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [
    {"name": "Gemini Models", "buckets": [
        {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.97, "reset_time": "2026-12-09T23:06:27Z"},
        {"id": "gemini-5h", "window": "five_hour", "remaining_fraction": 0.75, "reset_time": "2026-12-03T15:03:20Z"}]},
    {"name": "Claude and GPT models", "buckets": [
        {"id": "x-weekly", "window": "weekly", "remaining_fraction": 1, "reset_time": "1970-01-01T00:00:00Z"}]}]}}}


def agy_payload(now):
    """重置时间相对给定时刻生成，测试不会随日期失效。"""
    d = json.loads(json.dumps(AGY))
    b = d["command"]["data"]["groups"][0]["buckets"]
    b[0]["reset_time"] = (now + timedelta(days=6)).strftime("%Y-%m-%dT%H:%M:%SZ")
    b[1]["reset_time"] = (now + timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return d


class QuotaTest(unittest.TestCase):
    def test_agy_usage_uses_gemini_group(self):
        q = parse_agy_usage(json.dumps(AGY), NOW)
        self.assertEqual(q["primary"]["used_percent"], 25.0)
        self.assertEqual(q["primary"]["window_minutes"], 300)
        self.assertAlmostEqual(q["secondary"]["used_percent"], 3.0)
        self.assertEqual(q["secondary"]["window_minutes"], 10080)
        self.assertEqual(q["secondary"]["resets_at"], "2026-12-09T23:06:27.000Z")

    def test_no_double_rounding_and_expired_window_unknown(self):
        d = json.loads(json.dumps(AGY))
        d["command"]["data"]["groups"][0]["buckets"][1]["remaining_fraction"] = 0.2452
        q = parse_agy_usage(json.dumps(d), NOW)
        self.assertAlmostEqual(q["primary"]["used_percent"], 75.48)
        # 过了重置时间的窗口显示未知，而不是 0%
        later = datetime(2026, 12, 3, 16, 0, tzinfo=UTC)
        q = parse_agy_usage(json.dumps(d), later)
        self.assertIsNone(q["primary"])
        self.assertIsNotNone(q["secondary"])

    def test_agy_usage_garbage(self):
        self.assertIsNone(parse_agy_usage('{"status":"SUCCESS"}', NOW))
        with self.assertRaises(ValueError):
            parse_agy_usage("not json", NOW)

    def test_gemini_quota_runs_command_in_background(self):
        with tempfile.TemporaryDirectory() as d:
            fake = Path(d) / "agy"
            now = datetime.now(UTC)
            fake.write_text("#!/bin/sh\ncat <<'X'\n" + json.dumps(agy_payload(now)) + "\nX\n")
            fake.chmod(0o755)
            g = GeminiQuota(command=str(fake))
            g.get(now)
            for _ in range(50):
                if g.get(now):
                    break
                time.sleep(0.05)
            self.assertAlmostEqual(g.get(now)["primary"]["used_percent"], 25.0)
            # 缓存窗口过了重置时间：显示未知并立刻去取新数
            g.value["primary"]["resets_at"] = "2000-01-01T00:00:00.000Z"
            g.fetched = time.monotonic() - 20
            self.assertIsNone(g.get(now)["primary"])
            self.assertTrue(g.busy or g.value["primary"]["resets_at"] != "2000-01-01T00:00:00.000Z")
            self.assertIsNone(GeminiQuota(command="").get(NOW))
            self.assertIsNone(GeminiQuota(command=str(Path(d) / "missing")).get(NOW))
            # 只写命令名时按 PATH 找
            old = os.environ.get("PATH", "")
            os.environ["PATH"] = d + os.pathsep + old
            try:
                self.assertEqual(GeminiQuota(command="agy").command, str(fake))
            finally:
                os.environ["PATH"] = old


    def test_claude_usage_parse(self):
        raw = json.dumps({"five_hour": {"utilization": 42.5, "resets_at": "2026-12-03T12:00:00+00:00"},
                          "seven_day": {"utilization": 10, "resets_at": "2026-12-08T00:00:00Z"},
                          "seven_day_opus": None})
        q = parse_claude_usage(raw, NOW, "max")
        self.assertEqual(q["plan"], "max")
        self.assertEqual(q["primary"]["used_percent"], 42.5)
        self.assertEqual(q["primary"]["window_minutes"], 300)
        self.assertEqual(q["secondary"]["window_minutes"], 10080)
        self.assertIsNone(parse_claude_usage("{}", NOW))

    def test_claude_usage_refuses_redirect(self):
        import http.server, threading
        from quota import fetch_claude_usage
        import quota as qm
        got = []

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                got.append((self.path, self.headers.get("Authorization")))
                if self.path == "/usage":
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_address[1]}/elsewhere")
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"{}")

        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        old = qm.USAGE_URL
        qm.USAGE_URL = f"http://127.0.0.1:{srv.server_address[1]}/usage"
        try:
            with self.assertRaises(urllib.error.HTTPError):
                fetch_claude_usage("secret")
        finally:
            qm.USAGE_URL = old
            srv.shutdown()
            srv.server_close()
        self.assertEqual([p for p, _ in got], ["/usage"])

    def wait(self, q):
        q.get(NOW)
        for _ in range(50):
            if not q.busy:
                break
            time.sleep(0.02)

    def test_claude_quota_states(self):
        future = (time.time() + 3600) * 1000
        body = json.dumps({"five_hour": {"utilization": 5, "resets_at": "2099-01-01T00:00:00Z"}})
        seen = []
        q = ClaudeQuota(read_login=lambda: ("tok", future, "pro"), fetch=lambda t: seen.append(t) or body, enabled=True)
        self.wait(q)
        self.assertEqual(q.get(NOW)["primary"]["used_percent"], 5)
        self.assertEqual(seen, ["tok"])
        # 没登录
        q = ClaudeQuota(read_login=lambda: None, fetch=lambda t: body, enabled=True)
        self.wait(q)
        self.assertIsNone(q.get(NOW))
        self.assertIn("没登录", q.get_note())
        # 令牌过期：不去查
        q = ClaudeQuota(read_login=lambda: ("tok", 1000, None), fetch=lambda t: self.fail("不该查"), enabled=True)
        self.wait(q)
        self.assertIn("过期", q.get_note())
        # 401
        def deny(t):
            raise urllib.error.HTTPError("u", 401, "no", {}, None)
        q = ClaudeQuota(read_login=lambda: ("tok", future, None), fetch=deny, enabled=True)
        self.wait(q)
        self.assertIn("重新登录", q.get_note())
        # 先查到额度，之后退出登录：旧额度要清掉，显示原因
        state = {"login": ("tok", future, None)}
        q = ClaudeQuota(read_login=lambda: state["login"], fetch=lambda t: body, enabled=True)
        self.wait(q)
        self.assertIsNotNone(q.get(NOW))
        state["login"] = None
        q.fetched = 0
        self.wait(q)
        self.assertIsNone(q.get(NOW))
        self.assertIn("没登录", q.get_note())
        # 关闭时不读凭证
        q = ClaudeQuota(read_login=lambda: self.fail("不该读"), fetch=deny, enabled=False)
        self.assertIsNone(q.get(NOW))


class StaleQuotaTests(unittest.TestCase):
    def test_failing_refresh_keeps_old_value_only_for_a_while(self):
        with tempfile.TemporaryDirectory() as d:
            fake = Path(d) / "agy"
            now = datetime.now(UTC)
            fake.write_text("#!/bin/sh\ncat <<'X'\n" + json.dumps(agy_payload(now)) + "\nX\n")
            fake.chmod(0o755)
            g = GeminiQuota(command=str(fake))
            g.fetched = time.monotonic()  # 只用下面手动的 refresh()，不让 get() 在后台另起一次
            g.refresh()
            self.assertIsNotNone(g.get(now))
            # 之后 agy 坏了：一阵子内还显示上次的数，并写一行日志
            fake.write_text("#!/bin/sh\necho oops >&2\nexit 3\n")
            with unittest.mock.patch("sys.stderr") as err:
                g.refresh()
                g.refresh()
            self.assertEqual(sum("取数失败" in str(c) for c in err.write.call_args_list), 1)
            self.assertIn("退出码 3", g.last_error)
            self.assertIsNotNone(g.get(now))
            self.assertEqual(g.get_note(), "最近读不到新数")
            # 太久没取到新数：不再挂着旧数
            g.ok_at -= g.stale + 1
            self.assertIsNone(g.get(now))
            # 恢复后重新显示
            fake.write_text("#!/bin/sh\ncat <<'X'\n" + json.dumps(agy_payload(now)) + "\nX\n")
            g.refresh()
            self.assertIsNotNone(g.get(now))
            self.assertIsNone(g.last_error)


class RefreshFailureTests(unittest.TestCase):
    def quota(self, results):
        q = ClaudeQuota(read_login=lambda: None, enabled=True, read_cached=lambda now: (None, None))
        q.fetched = time.monotonic()
        q.fetch = lambda: results.pop(0)
        return q

    def test_returned_failures_are_logged_when_reason_changes(self):
        q = self.quota([(None, "查询失败（429）"), (None, "查询失败（429）"), (None, "查询失败（503）")])
        with unittest.mock.patch("sys.stderr") as err:
            for _ in range(3):
                q.refresh()
        lines = [str(c) for c in err.write.call_args_list if "取数失败" in str(c)]
        self.assertEqual(len(lines), 2)
        self.assertIn("503", lines[1])

    def test_statusline_numbers_age_from_when_they_were_saved(self):
        cached = {"plan": None, "primary": {"used_percent": 42.0, "window_minutes": 300,
                                            "resets_at": "2099-01-01T00:00:00.000Z"}, "secondary": None}
        saved = time.time() - 899
        q = ClaudeQuota(read_login=lambda: ("tok", 1000, None), enabled=True, read_cached=lambda now: (cached, saved))
        q.fetched = time.monotonic()
        q.refresh()
        self.assertEqual(q.get(NOW)["primary"]["used_percent"], 42)
        self.assertEqual(q.ok_at, saved)
        # 之后接口一直报错：从保存那刻算满 15 分钟就不再显示
        q.fetch = lambda: (None, "查询失败（503）")
        q.refresh()
        q.ok_at -= 2
        self.assertIsNone(q.get(NOW))

    def test_busy_is_cleared_even_if_logging_fails(self):
        q = self.quota([(None, "查询失败（429）")])
        q.busy = True
        with unittest.mock.patch("sys.stderr") as err:
            err.write.side_effect = OSError("disk full")
            q.refresh()
        self.assertFalse(q.busy)
        q2 = self.quota([])
        q2.busy = True
        q2.fetch = lambda: (_ for _ in ()).throw(KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt):
            q2.refresh()
        self.assertFalse(q2.busy)


class StatuslineLimitsTests(unittest.TestCase):
    def write(self, d, saved, five=None, week=None):
        path = Path(d) / "limits.json"
        data = {"saved_at": saved}
        if five:
            data["five_hour"] = {"used_percentage": five[0], "resets_at": five[1]}
        if week:
            data["seven_day"] = {"used_percentage": week[0], "resets_at": week[1]}
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_reads_windows_and_drops_reset_ones(self):
        with tempfile.TemporaryDirectory() as d:
            later, earlier = NOW.timestamp() + 3600, NOW.timestamp() - 60
            path = self.write(d, 123.0, five=(42, later), week=(18, earlier))
            quota, saved = read_statusline_limits(NOW, path)
            self.assertEqual(saved, 123.0)
            self.assertEqual(quota["primary"]["used_percent"], 42)
            self.assertEqual(quota["primary"]["window_minutes"], 300)
            self.assertIsNone(quota["secondary"])
            path = self.write(d, 123.0, five=(42, earlier))
            self.assertEqual(read_statusline_limits(NOW, path), (None, 123.0))
        self.assertEqual(read_statusline_limits(NOW, "/no/such/file"), (None, None))

    def wait(self, q):
        q.get(NOW)
        for _ in range(100):
            if not q.busy:
                break
            time.sleep(0.02)

    def test_fresh_statusline_numbers_win_and_stale_ones_cover_an_expired_login(self):
        cached = {"plan": None, "primary": {"used_percent": 42.0, "window_minutes": 300,
                                            "resets_at": "2099-01-01T00:00:00.000Z"}, "secondary": None}
        q = ClaudeQuota(read_login=lambda: self.fail("新鲜的数不该再查"), fetch=lambda t: self.fail("不该查"),
                        enabled=True, read_cached=lambda now: (cached, time.time()))
        self.wait(q)
        self.assertEqual(q.get(NOW)["primary"]["used_percent"], 42)
        # 登录过期时，状态栏 15 分钟内存的数还能顶上
        q = ClaudeQuota(read_login=lambda: ("tok", 1000, None), fetch=lambda t: self.fail("过期不该查"),
                        enabled=True, read_cached=lambda now: (cached, time.time() - 700))
        self.wait(q)
        self.assertEqual(q.get(NOW)["primary"]["used_percent"], 42)
        # 一天前存的就太旧了：不显示，说明登录过期
        q = ClaudeQuota(read_login=lambda: ("tok", 1000, None), fetch=lambda t: self.fail("过期不该查"),
                        enabled=True, read_cached=lambda now: (cached, time.time() - 86400))
        self.wait(q)
        self.assertIsNone(q.get(NOW))
        self.assertIn("过期", q.get_note())
        q = ClaudeQuota(read_login=lambda: ("tok", 1000, None), fetch=lambda t: self.fail("过期不该查"),
                        enabled=True, read_cached=lambda now: (None, None))
        self.wait(q)
        self.assertIsNone(q.get(NOW))
        self.assertIn("过期", q.get_note())


if __name__ == "__main__":
    unittest.main()
