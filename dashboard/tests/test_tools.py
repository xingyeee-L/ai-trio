"""工作流安装和命令行工具的测试。"""
import importlib.machinery
import importlib.util
import io
import json
import os
import shlex
import stat
import tempfile
import unittest
import urllib.request
import urllib.response
from contextlib import redirect_stdout
from email.message import Message
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[2] / "bin" / "ai-event"
loader = importlib.machinery.SourceFileLoader("ai_event", str(SCRIPT))
spec = importlib.util.spec_from_loader("ai_event", loader)
ai_event = importlib.util.module_from_spec(spec)
loader.exec_module(ai_event)


class AgyJsonTests(unittest.TestCase):
    def run_parse(self, raw):
        with tempfile.TemporaryDirectory() as d:
            rawf, usage = Path(d) / "raw", Path(d) / "usage"
            rawf.write_text(raw, encoding="utf-8")
            out = io.StringIO()
            with redirect_stdout(out):
                rc = ai_event.cmd_agy_json(str(rawf), str(usage))
            used = json.loads(usage.read_text()) if usage.exists() else None
            return rc, out.getvalue(), used

    def test_success_prints_answer_and_saves_usage(self):
        rc, out, used = self.run_parse(json.dumps({"status": "SUCCESS", "response": "你好",
                                                   "usage": {"input_tokens": 10, "output_tokens": 2, "cache_read_tokens": 30}}))
        self.assertEqual((rc, out), (0, "你好\n"))
        self.assertEqual(used, {"input_tokens": 10, "output_tokens": 2, "cache_read_tokens": 30})

    def test_empty_answer_with_blocked_action_is_a_visible_failure(self):
        rc, out, used = self.run_parse(json.dumps({"status": "SUCCESS", "response": "",
                                                   "denied_actions": [{"action": "command", "display_name": "Bash"}],
                                                   "usage": {"input_tokens": 5, "output_tokens": 1}}))
        self.assertEqual(rc, 1)
        self.assertIn("被拦下的操作：Bash", out)
        self.assertEqual(used["input_tokens"], 5)

    def test_raw_control_characters_inside_strings_still_parse(self):
        raw = '{"status":"SUCCESS","response":"第一行\t第二行"}'
        rc, out, _ = self.run_parse(raw)
        self.assertEqual((rc, out), (0, "第一行\t第二行\n"))

    def test_error_status_and_non_json_fail(self):
        rc, out, _ = self.run_parse(json.dumps({"status": "ERROR", "response": "", "error": "超时"}))
        self.assertEqual(rc, 1)
        self.assertIn("错误：超时", out)
        rc, out, _ = self.run_parse("jetski: no output")
        self.assertEqual((rc, out), (1, "jetski: no output"))


class EventFileTests(unittest.TestCase):
    def test_events_are_private_and_relative_path_is_made_absolute(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {"AIDASH_EVENTS": "sub/events.jsonl"}):
            cwd = os.getcwd()
            os.chdir(d)
            try:
                path = ai_event.events_path()
                ai_event.append({"x": 1})
            finally:
                os.chdir(cwd)
            self.assertTrue(os.path.isabs(path))
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

    def test_failed_permission_tightening_skips_the_write(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {"AIDASH_EVENTS": f"{d}/e.jsonl"}), \
                patch.object(ai_event.os, "fchmod", side_effect=OSError("no")):
            ai_event.append({"x": 1})
            self.assertEqual(Path(f"{d}/e.jsonl").read_text(), "")

    def test_task_starting_with_dashes_is_recorded(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {"AIDASH_EVENTS": f"{d}/e.jsonl"}):
            with patch("sys.argv", ["ai-event", "start", "--agent", "gemini", "--run", "r", "--pid", "1",
                                    "--role", "plan", "--cwd", "/", "--log", "/l", "--task=--help"]):
                ai_event.main()
            row = json.loads(Path(f"{d}/e.jsonl").read_text())
            self.assertEqual(row["task"], "--help")


def log_modes(home):
    """完整输出目录和里面每个文件的权限，应该只有自己能读。"""
    logs = home / "ai-workflow" / "logs"
    return {p.name: stat.S_IMODE(p.stat().st_mode) for p in [logs, *logs.iterdir()]}


class AgyAskScriptTests(unittest.TestCase):
    """用假的 agy 跑真的 agy-ask：重试条件和两次用量合计。"""

    def run_script(self, outputs, flags=(), env_extra=None):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            bindir = d / "bin"; bindir.mkdir()
            calls = d / "calls"
            replies = d / "replies"; replies.mkdir()
            for i, out in enumerate(outputs):
                (replies / str(i)).write_text(json.dumps(out), encoding="utf-8")
            fake = bindir / "agy"
            fake.write_text(f"""#!/bin/bash
n=$(cat {calls} 2>/dev/null || echo 0); echo $((n+1)) > {calls}
printf '%s\n' "$@" > {d}/args
cat {replies}/$n
""")
            fake.chmod(0o755)
            (bindir / "ai-event").symlink_to(SCRIPT)
            env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}", HOME=str(d),
                       AIDASH_EVENTS=str(d / "events.jsonl"), **(env_extra or {}))
            env.pop("AGY_ASK_MODEL", None) if not env_extra else None
            import subprocess
            r = subprocess.run(["bash", str(SCRIPT.parent / "agy-ask"), *flags, str(d), "测试任务"],
                               env=env, capture_output=True, text=True, timeout=60)
            events = [json.loads(l) for l in (d / "events.jsonl").read_text().splitlines()]
            self.log_modes = log_modes(d)
            self.args = (d / "args").read_text().splitlines()
            return r, int(calls.read_text()), events

    def test_blocked_command_retries_once_and_sums_usage(self):
        blocked = {"status": "SUCCESS", "response": "", "denied_actions": [{"action": "command"}],
                   "usage": {"input_tokens": 10, "output_tokens": 1}}
        ok = {"status": "SUCCESS", "response": "答案", "usage": {"input_tokens": 20, "output_tokens": 2}}
        r, calls, events = self.run_script([blocked, ok])
        self.assertEqual((r.returncode, calls), (0, 2))
        self.assertIn("答案", r.stdout)
        end = events[-1]
        self.assertEqual((end["event"], end["exit_code"]), ("end", 0))
        self.assertEqual(end["usage"], {"input_tokens": 30, "output_tokens": 3})
        self.assertEqual(self.log_modes, {"logs": 0o700, **{k: 0o600 for k in self.log_modes if k != "logs"}})
        self.assertGreater(len(self.log_modes), 1)

    def test_only_subagent_blocked_does_not_retry(self):
        blocked = {"status": "SUCCESS", "response": "", "denied_actions": [{"action": "subagent"}],
                   "usage": {"input_tokens": 10, "output_tokens": 1}}
        r, calls, events = self.run_script([blocked, blocked])
        self.assertEqual((r.returncode, calls), (1, 1))
        self.assertEqual(events[-1]["exit_code"], 1)


class AgyAskModelTests(unittest.TestCase):
    """读和查用快的模型，出方案和改文案用强的；AGY_ASK_MODEL 能盖过默认。"""
    OK = {"status": "SUCCESS", "response": "答案", "usage": {"input_tokens": 1, "output_tokens": 1}}

    def model(self, flags=(), env_extra=None):
        t = AgyAskScriptTests()
        r, _, events = t.run_script([self.OK], flags, env_extra)
        self.assertEqual(r.returncode, 0, r.stderr)
        return t.args[t.args.index("--model") + 1], events[0]["role"], t.args[t.args.index("-p") + 1]

    def test_model_follows_role(self):
        import re
        text = (SCRIPT.parent / "agy-ask").read_text(encoding="utf-8")
        quick = re.search(r'QUICK_MODEL="([^"]+)"', text).group(1)
        deep = re.search(r'DEEP_MODEL="([^"]+)"', text).group(1)
        self.assertNotEqual(quick, deep)
        model, role, prompt = self.model(["--read"])
        self.assertEqual((model, role), (quick, "read"))
        self.assertIn("调查员", prompt)
        self.assertEqual(self.model()[:2], (deep, "plan"))
        self.assertEqual(self.model(["--copy"])[:2], (deep, "copy"))
        self.assertEqual(self.model(["--read"], {"AGY_ASK_MODEL": "x-model"})[0], "x-model")


class AgyAskPromptTests(unittest.TestCase):
    def test_commands_named_in_the_prompt_match_the_ones_the_sandbox_allows(self):
        import re
        text = (SCRIPT.parent / "agy-ask").read_text(encoding="utf-8")
        view = re.findall(r'"([^"]+)"', re.search(r"view = \[(.*?)\]", text).group(1))
        plain = view + re.findall(r'"([^"]+)"', re.search(r"plain = view \+ \[(.*?)\]", text).group(1))
        line = re.search(r"cmds_text='单条 (.*?)（", text).group(1)
        self.assertEqual(sorted(line.split("、")), sorted(plain))
        # 初次提示和被拦后重试的提示都用这一份清单
        self.assertEqual(text.count("只能用${cmds_text}"), 2)


class CodexWorkerScriptTests(unittest.TestCase):
    """用假的 codex 跑真的 codex-worker：审查模式的提示、记账角色、审查期间改了文件要报出来。"""

    def run_script(self, args, touch=False, staged=False):
        import subprocess
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            repo = d / "repo"; repo.mkdir()
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / "a.txt").write_text("x")
            if staged:
                subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True)
                (repo / "a.txt").write_text("xy")
            bindir = d / "bin"; bindir.mkdir()
            prompt = d / "prompt"
            fake = bindir / "codex"
            fake.write_text(f"""#!/bin/bash
for a in "$@"; do last="$a"; done
printf '%s' "$last" > {prompt}
printf '%s\n' "$@" > {d}/args
{"echo changed >> a.txt" if touch else ":"}
echo "session id: 0123abcd-0000-0000-0000-000000000000"
""")
            fake.chmod(0o755)
            (bindir / "ai-event").symlink_to(SCRIPT)
            env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}", HOME=str(d),
                       AIDASH_EVENTS=str(d / "events.jsonl"))
            env.pop("CODEX_WORKER_EFFORT", None)
            r = subprocess.run(["bash", str(SCRIPT.parent / "codex-worker"), *args(repo), "看一下改动"],
                               env=env, capture_output=True, text=True, timeout=60)
            events = [json.loads(l) for l in (d / "events.jsonl").read_text().splitlines()]
            self.log_modes = log_modes(d)
            self.effort = next(a for a in (d / "args").read_text().splitlines() if a.startswith("model_reasoning_effort="))
            self.args = (d / "args").read_text().splitlines()
            return r, prompt.read_text(), events

    def test_review_mode_uses_review_rules_and_is_recorded_as_review(self):
        r, prompt, events = self.run_script(lambda repo: ["--review", str(repo)])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("只审查，不修改", prompt)
        self.assertIn("必须修", prompt)
        self.assertEqual(events[0]["role"], "review")
        self.assertEqual(self.log_modes, {"logs": 0o700, **{k: 0o600 for k in self.log_modes if k != "logs"}})
        self.assertGreater(len(self.log_modes), 1)

    def test_review_that_changes_files_is_reported_and_fails(self):
        r, _, _ = self.run_script(lambda repo: ["--review", str(repo)], touch=True)
        self.assertEqual(r.returncode, 3)
        self.assertIn("审查期间工作树有变化", r.stderr)

    def test_resumed_review_still_carries_review_rules_and_hint_keeps_review(self):
        r, prompt, events = self.run_script(lambda repo: ["--review", "--resume", "0123abcd", str(repo)])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("只审查，不修改", prompt)
        self.assertIn("codex-worker --review --resume", r.stderr)
        self.assertEqual(events[0]["role"], "review")

    def test_review_that_edits_an_already_changed_staged_file_is_caught(self):
        r, _, _ = self.run_script(lambda repo: ["--review", str(repo)], touch=True, staged=True)
        self.assertEqual(r.returncode, 3)

    def test_coding_mode_keeps_coding_rules(self):
        r, prompt, events = self.run_script(lambda repo: [str(repo)], touch=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("你是执行工程师", prompt)
        self.assertEqual(events[0]["role"], "code")


class CodexWorkerKeepsHandsOffAppsTests(unittest.TestCase):
    """Codex 自己开浏览器截图、用电脑控制插件，会弄崩或退出用户正开着的 Chrome 和 Python 程序。"""

    def test_every_mode_disables_browser_plugins_and_forbids_launching_apps(self):
        plugins = ["browser", "chrome", "computer-use", "unified-computer-use"]
        for args in (lambda repo: [str(repo)], lambda repo: ["--small", str(repo)],
                     lambda repo: ["--review", str(repo)], lambda repo: ["--resume", "0123abcd", str(repo)],
                     lambda repo: ["--small", "--resume", "0123abcd", str(repo)],
                     lambda repo: ["--review", "--resume", "0123abcd", str(repo)]):
            t = CodexWorkerScriptTests()
            r, prompt, _ = t.run_script(args)
            self.assertEqual(r.returncode, 0, r.stderr)
            for p in plugins:
                i = t.args.index(f"plugins.{p}@openai-bundled.enabled=false")
                self.assertEqual(t.args[i - 1], "-c")
            a = args(Path("."))
            if "--resume" not in a or "--review" in a:
                self.assertIn("不启动、不退出、不操控任何浏览器", prompt)


class CodexWorkerEffortTests(unittest.TestCase):
    """小改动用 medium，成块代码用 high，审查用 xhigh；续接时保持同一档。"""

    def effort(self, args):
        t = CodexWorkerScriptTests()
        r, _, events = t.run_script(args)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.last_stderr = r.stderr
        return t.effort.split("=", 1)[1].strip('"'), events[0]["role"]

    def test_effort_follows_task_size(self):
        self.assertEqual(self.effort(lambda repo: ["--small", str(repo)]), ("medium", "code"))
        self.assertIn("codex-worker --small --resume", self.last_stderr)
        self.assertEqual(self.effort(lambda repo: [str(repo)]), ("high", "code"))
        self.assertEqual(self.effort(lambda repo: ["--review", str(repo)]), ("xhigh", "review"))
        self.assertEqual(self.effort(lambda repo: ["--small", "--resume", "0123abcd", str(repo)]), ("medium", "resume"))


class SetupCopiesEverythingTests(unittest.TestCase):
    def test_every_dashboard_module_is_installed(self):
        """看板新加的 .py 文件没写进 setup.sh 的复制清单，装好后看板会起不来。"""
        import re
        root = SCRIPT.parent.parent
        line = next(l for l in (root / "setup.sh").read_text(encoding="utf-8").splitlines() if '"$WF/dashboard/"' in l)
        copied = set(re.findall(r'\$SRC/dashboard/([\w.]+)"', line))
        needed = {p.name for p in (root / "dashboard").glob("*.py")} | {"index.html"}
        self.assertEqual(needed - copied, set())


class ShellScriptStyleTests(unittest.TestCase):
    def test_variable_right_before_chinese_text_uses_braces(self):
        """$var 后面紧跟中文时，bash 会把中文字节当成变量名的一部分，要写成 ${var}。"""
        import re
        root = SCRIPT.parent.parent
        scripts = [*root.glob("bin/*"), root / "setup.sh", root / "pet" / "build.sh", *root.glob("publish.sh")]
        bad = [f"{p.name}:{i}" for p in scripts if p.is_file()
               for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
               if re.search(r"\$[A-Za-z_][A-Za-z0-9_]*[^\x00-\x7f]", line)]
        self.assertEqual(bad, [])


class SettingsMergeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        setup = SCRIPT.parent.parent / "setup.sh"
        block = setup.read_text(encoding="utf-8").split('\nSETTINGS="$settings" ', 1)[1]
        code = block.split("\n", 1)[1].split("\nPY\n", 1)[0]
        cls.merge_code = compile(code, str(setup), "exec")

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name).resolve() / "home with spaces"
        self.settings = self.home / ".claude" / "settings.json"
        self.settings.parent.mkdir(parents=True)
        self.quota = str(self.home / "ai-workflow/bin/ai-quota")
        self.status = str(self.home / "ai-workflow/bin/ai-statusline")

    def merge(self):
        out = io.StringIO()
        with patch.dict(os.environ, SETTINGS=str(self.settings), QUOTA_CMD=self.quota, STATUS_CMD=self.status), \
                redirect_stdout(out):
            try:
                exec(self.merge_code, {})
            except SystemExit as exc:
                return exc.code, out.getvalue()
        return 0, out.getvalue()

    def test_new_settings_are_private_and_quote_commands(self):
        rc, out = self.merge()
        self.assertEqual(rc, 0, out)
        data = json.loads(self.settings.read_bytes())
        hook, = data["hooks"]["UserPromptSubmit"][0]["hooks"]
        self.assertEqual(hook, {"type": "command", "command": shlex.quote(self.quota), "timeout": 5})
        self.assertEqual(data["statusLine"], {"type": "command", "command": shlex.quote(self.status)})
        self.assertEqual(stat.S_IMODE(self.settings.stat().st_mode), 0o600)
        self.assertEqual(list(self.settings.parent.iterdir()), [self.settings])

    def test_migrates_existing_commands_in_place_and_second_run_is_a_noop(self):
        data = {"hooks": {"UserPromptSubmit": [{"matcher": "", "hooks": [
            {"type": "command", "command": "custom-hook"},
            {"type": "command", "command": self.quota, "timeout": 9}]}]},
            "statusLine": {"type": "command", "command": self.status, "padding": 2}, "other": True}
        self.settings.write_text(json.dumps(data), encoding="utf-8")
        rc, out = self.merge()
        self.assertEqual(rc, 0, out)
        self.assertNotIn("你已经有自己的状态栏", out)
        data["hooks"]["UserPromptSubmit"][0]["hooks"][1]["command"] = shlex.quote(self.quota)
        data["statusLine"]["command"] = shlex.quote(self.status)
        self.assertEqual(json.loads(self.settings.read_bytes()), data)

        rc, out = self.merge()
        self.assertEqual(rc, 0, out)
        self.assertIn("已经接好", out)
        self.assertEqual(json.loads(self.settings.read_bytes()), data)
        self.assertEqual(len(list(self.settings.parent.glob("settings.json.bak.*"))), 1)

    def test_quoted_hook_is_recognized_when_keeping_a_custom_statusline(self):
        data = {"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": shlex.quote(self.quota)}]}]},
                "statusLine": {"type": "command", "command": "custom-statusline"}}
        self.settings.write_text(json.dumps(data), encoding="utf-8")
        rc, out = self.merge()
        self.assertEqual(rc, 0, out)
        self.assertIn("你已经有自己的状态栏", out)
        self.assertEqual(json.loads(self.settings.read_bytes()), data)
        self.assertEqual(list(self.settings.parent.iterdir()), [self.settings])

    def test_symlink_preserved_and_real_target_backed_up_with_original_mode(self):
        target = self.home / "config" / "claude.json"
        target.parent.mkdir()
        original = b'{ "other": true }\n'
        target.write_bytes(original)
        target.chmod(0o640)
        link = Path("../config/claude.json")
        self.settings.symlink_to(link)
        created = []
        mkstemp = tempfile.mkstemp

        def capture_file(*args, **kwargs):
            fd, name = mkstemp(*args, **kwargs)
            created.append((Path(name), stat.S_IMODE(os.fstat(fd).st_mode)))
            return fd, name

        with patch.object(tempfile, "mkstemp", side_effect=capture_file):
            rc, out = self.merge()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.settings.readlink(), link)
        self.assertTrue(json.loads(target.read_bytes())["other"])
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o640)
        backup, = target.parent.glob("claude.json.bak.*")
        self.assertEqual(backup.read_bytes(), original)
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o640)
        self.assertEqual(list(self.settings.parent.iterdir()), [self.settings])
        staged = [name for name, mode in created if name.name.startswith("claude.json.tmp.") and mode == 0o600]
        self.assertEqual(len(staged), 1)
        self.assertEqual(staged[0].parent, target.parent)
        self.assertFalse(staged[0].exists())

    def test_concurrent_save_stops_merge_and_cleans_up(self):
        self.settings.write_bytes(b'{ "other": true }\n')
        updated = b'{"other":true}\n'
        fchmod = os.fchmod

        def save_concurrently(fd, mode):
            self.settings.write_bytes(updated)
            fchmod(fd, mode)

        with patch.object(os, "fchmod", side_effect=save_concurrently):
            rc, out = self.merge()
        self.assertNotEqual(rc, 0)
        self.assertIn("设置在安装时被改过，请重跑 setup.sh", out)
        self.assertEqual(self.settings.read_bytes(), updated)
        self.assertEqual(list(self.settings.parent.iterdir()), [self.settings])

    def test_failed_replace_cleans_up_without_touching_original_or_fixed_tmp_path(self):
        self.settings.write_text("{}", encoding="utf-8")
        fixed_tmp = self.settings.with_suffix(".json.tmp")
        other_file = self.home / "untouched"
        other_file.write_text("keep", encoding="utf-8")
        fixed_tmp.symlink_to(other_file)
        with patch.object(os, "replace", side_effect=OSError("replace failed")), \
                self.assertRaisesRegex(OSError, "replace failed"):
            self.merge()
        self.assertEqual(self.settings.read_text(encoding="utf-8"), "{}")
        self.assertEqual(fixed_tmp.readlink(), other_file)
        self.assertEqual(other_file.read_text(encoding="utf-8"), "keep")
        self.assertCountEqual(self.settings.parent.iterdir(), [self.settings, fixed_tmp])


def load_tool(name):
    path = SCRIPT.parent / name
    ld = importlib.machinery.SourceFileLoader(name.replace("-", "_"), str(path))
    sp = importlib.util.spec_from_loader(ld.name, ld)
    mod = importlib.util.module_from_spec(sp)
    ld.exec_module(mod)
    return mod


class StatuslineTests(unittest.TestCase):
    def run_tool(self, data, d):
        import subprocess
        env = dict(os.environ, AIDASH_CLAUDE_LIMITS=str(Path(d) / "state" / "limits.json"))
        return subprocess.run(["python3", str(SCRIPT.parent / "ai-statusline")], input=data, env=env,
                              capture_output=True, text=True, timeout=10)

    def test_saves_limits_privately_and_shows_them(self):
        with tempfile.TemporaryDirectory() as d:
            data = {"model": {"display_name": "Opus"}, "rate_limits": {
                "five_hour": {"used_percentage": 41.6, "resets_at": 4102444800},
                "seven_day": {"used_percentage": 18, "resets_at": 4102444800}}}
            r = self.run_tool(json.dumps(data), d)
            self.assertEqual((r.returncode, r.stdout.strip()), (0, "Opus  Claude 额度已用 5小时 42% · 本周 18%"))
            path = Path(d) / "state" / "limits.json"
            saved = json.loads(path.read_text())
            self.assertEqual(saved["five_hour"], {"used_percentage": 41.6, "resets_at": 4102444800})
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
            # 没有额度字段（会话刚开始）：不覆盖已存的数
            r = self.run_tool(json.dumps({"model": {"display_name": "Opus"}}), d)
            self.assertEqual((r.returncode, r.stdout.strip()), (0, "Opus"))
            self.assertEqual(json.loads(path.read_text())["seven_day"]["used_percentage"], 18)
            # 乱输入也不出错
            self.assertEqual(self.run_tool("not json", d).returncode, 0)


class QuotaLineTests(unittest.TestCase):
    def test_line_reports_each_agent_and_who_to_offload_to(self):
        from datetime import datetime, timezone
        ai_quota = load_tool("ai-quota")
        now = datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc)
        snap = {"agents": {
            "claude": {"quota": {"primary": {"used_percent": 72.4, "resets_at": "2026-12-05T11:30:00Z"},
                                 "secondary": {"used_percent": 30}}},
            "codex": {"quota": {"primary": None, "secondary": {"used_percent": 12}}},
            "gemini": {"quota": None, "quota_note": "agy 没装"}}}
        self.assertEqual(ai_quota.line(snap, now),
                         "【三家额度已用】Claude 5小时 72%（1小时30分后重置）、本周 30%；Codex 本周 12%；"
                         "Gemini 读不到（agy 没装）。偏紧：Claude，能派的优先派给 Codex。")
        snap["agents"]["claude"]["quota"]["primary"]["used_percent"] = 10
        self.assertEqual(ai_quota.line(snap, now).count("偏紧"), 0)

    def test_labels_follow_window_minutes_in_both_slots(self):
        ai_quota = load_tool("ai-quota")
        snap = {"agents": {
            "claude": {"quota": {"primary": {"used_percent": 12, "window_minutes": 1440},
                                 "secondary": {"used_percent": 33, "window_minutes": 4320}}},
            "codex": {"quota": {"primary": {"used_percent": 16, "window_minutes": 10080},
                                "secondary": {"used_percent": 25, "window_minutes": 300}}},
            "gemini": {"quota": {"primary": {"used_percent": 4, "window_minutes": 90},
                                 "secondary": {"used_percent": 8, "window_minutes": 30}}}}}
        self.assertEqual(ai_quota.line(snap), "【三家额度已用】Claude 24小时 12%、3天 33%；"
                         "Codex 本周 16%、5小时 25%；Gemini 1小时30分 4%、30分钟 8%。")


class QuotaRequestTests(unittest.TestCase):
    DASHBOARD = b'{"agents": {"claude": {}, "codex": {}, "gemini": {}}}'

    def run_tool(self, port, redirect=None, body=DASHBOARD):
        ai_quota = load_tool("ai-quota")
        env = {"HOME": "/unused", "http_proxy": "http://proxy.invalid:8080", "no_proxy": ""}
        if port is not None:
            env["AIDASH_PORT"] = port
        out = io.StringIO()
        headers = Message()
        code = 200
        if redirect:
            code = 302
            headers["Location"] = redirect
        with patch.dict(os.environ, env, clear=True), redirect_stdout(out), \
                patch.object(urllib.request.HTTPHandler, "do_open", autospec=True) as http_open, \
                patch.object(ai_quota.subprocess, "Popen") as start:
            def response(handler, connection, request):
                result = urllib.response.addinfourl(io.BytesIO(body), headers, request.full_url, code)
                result.msg = "Found" if redirect else "OK"
                return result

            http_open.side_effect = response
            ai_quota.main()
        return out.getvalue(), [call.args[2] for call in http_open.call_args_list], start

    def test_direct_request_uses_valid_port_or_defaults_to_8765(self):
        cases = [("1", "1"), ("65535", "65535")]
        # 带前导零的不认，免得和 ai-dash 记下的进程命令行对不上
        cases += [(value, "8765") for value in ("08900", None, "", "0", "65536", "-1", "+123", "1_234", " 123", "abc")]
        for port, expected in cases:
            with self.subTest(port=port):
                out, requests, start = self.run_tool(port)
                request, = requests
                self.assertEqual(request.full_url, f"http://127.0.0.1:{expected}/api/snapshot")
                self.assertEqual(request.host, f"127.0.0.1:{expected}")
                self.assertFalse(request.has_proxy())
                self.assertIn("【三家额度已用】", out)
                start.assert_not_called()

    def test_other_service_on_port_is_not_quoted(self):
        out, _, start = self.run_tool("8765", body=b'{"agents": {"claude": {"quota_note": "INJECTED"}}}')
        self.assertNotIn("INJECTED", out)
        self.assertIn("不是看板", out)
        start.assert_not_called()

    def test_redirect_is_rejected_and_dashboard_starts_with_default_port(self):
        for location in ("http://elsewhere.invalid/quota", "/another-path"):
            with self.subTest(location=location):
                out, requests, start = self.run_tool("invalid", redirect=location)
                self.assertEqual([r.full_url for r in requests], ["http://127.0.0.1:8765/api/snapshot"])
                self.assertIn("暂时读不到", out)
                start.assert_called_once()
                self.assertEqual(start.call_args.kwargs["env"]["AIDASH_PORT"], "8765")


if __name__ == "__main__":
    unittest.main()
