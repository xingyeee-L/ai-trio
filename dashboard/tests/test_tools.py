"""派活脚本辅助工具 ai-event 的测试。"""
import importlib.machinery
import importlib.util
import io
import json
import os
import stat
import tempfile
import unittest
from contextlib import redirect_stdout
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

    def run_script(self, outputs):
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
cat {replies}/$n
""")
            fake.chmod(0o755)
            (bindir / "ai-event").symlink_to(SCRIPT)
            env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}", HOME=str(d),
                       AIDASH_EVENTS=str(d / "events.jsonl"))
            import subprocess
            r = subprocess.run(["bash", str(SCRIPT.parent / "agy-ask"), str(d), "测试任务"],
                               env=env, capture_output=True, text=True, timeout=60)
            events = [json.loads(l) for l in (d / "events.jsonl").read_text().splitlines()]
            self.log_modes = log_modes(d)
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
{"echo changed >> a.txt" if touch else ":"}
echo "session id: 0123abcd-0000-0000-0000-000000000000"
""")
            fake.chmod(0o755)
            (bindir / "ai-event").symlink_to(SCRIPT)
            env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}", HOME=str(d),
                       AIDASH_EVENTS=str(d / "events.jsonl"))
            r = subprocess.run(["bash", str(SCRIPT.parent / "codex-worker"), *args(repo), "看一下改动"],
                               env=env, capture_output=True, text=True, timeout=60)
            events = [json.loads(l) for l in (d / "events.jsonl").read_text().splitlines()]
            self.log_modes = log_modes(d)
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


if __name__ == "__main__":
    unittest.main()
