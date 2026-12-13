import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


TOOL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOL))

from agent_output import parse_output
from config_toml import parse_subset, tomllib
from run import Task, scoring_id


def command(*args, cwd, env=None):
    result = subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise AssertionError(f"Command {args} failed:\n{result.stdout}\n{result.stderr}")
    return result.stdout


def make_tool(target):
    target.mkdir()
    for path in [*TOOL.glob("*.py"), TOOL / "agents.toml"]:
        shutil.copy2(path, target / path.name)
    (target / "tests").mkdir()
    (target / "results").mkdir()
    shutil.copy2(TOOL / "tests" / "fake_agent.py", target / "tests" / "fake_agent.py")
    shutil.copytree(TOOL / "tasks" / "example", target / "tasks" / "example",
                    ignore=shutil.ignore_patterns("fixture-repo", "__pycache__"))
    repo = target / "tasks" / "example" / "fixture-repo"
    repo.mkdir()
    command("git", "init", "-q", cwd=repo)
    (repo / "calculator.py").write_text("def add(left, right):\n    return 0\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_calculator.py").write_text("# Original public tests.\n", encoding="utf-8")
    (repo / ".gitignore").write_text("/.venv/\n__pycache__/\n/fixture-data\n", encoding="utf-8")
    (repo / "fixture-data").write_text("Tracked despite the ignore rule.\n", encoding="utf-8")
    script = repo / "fixture-script"
    script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    script.chmod(0o755)
    (repo / "fixture-link").symlink_to(script.name)
    command("git", "add", ".", cwd=repo)
    command("git", "add", "--force", "fixture-data", cwd=repo)
    commit_tree = ("git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.org",
                   "-c", "commit.gpgsign=false", "commit-tree")
    tree = command("git", "write-tree", cwd=repo).strip()
    base = command(*commit_tree, tree, "-m", "Base fixture", cwd=repo).strip()
    command("git", "update-ref", "refs/tags/fixture-base", base, cwd=repo)
    (repo / "later.txt").write_text("This belongs to a later commit.\n", encoding="utf-8")
    command("git", "add", "later.txt", cwd=repo)
    tree = command("git", "write-tree", cwd=repo).strip()
    head = command(*commit_tree, tree, "-p", base, "-m", "Advance the default branch", cwd=repo).strip()
    command("git", "update-ref", "HEAD", head, cwd=repo)
    return target


def fake_env(**overrides):
    return {key: value for key, value in os.environ.items()
            if not key.startswith("FAKE_") and key not in ("AGENT_REVIEW_WORKDIR", "CODEX_HOME")} | overrides


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name).resolve()
        self.tool = make_tool(self.temp / "experiment")
        self.work_root = self.temp / "workspaces"
        self.results = self.tool / "results" / "runs.jsonl"

    def run_workflow(self, workflow, repeat=1, **env):
        command(sys.executable, "run.py", "--task", "example", "--workflow", workflow,
                "--primary", "fake", "--reviewer", "fake", "--repeat", str(repeat),
                cwd=self.tool, env=fake_env(**({"AGENT_REVIEW_WORKDIR": str(self.work_root)} | env)))
        return [json.loads(line) for line in self.results.read_text(encoding="utf-8").splitlines()][-repeat:]

    def directory(self, row):
        return self.tool / "runs" / row["run_id"]

    def set_task_field(self, key, value):
        task = self.tool / "tasks" / "example" / "task.toml"
        lines = task.read_text(encoding="utf-8").splitlines()
        task.write_text("\n".join(f"{key} = {json.dumps(value)}" if line.startswith(f"{key} = ") else line
                                  for line in lines) + "\n", encoding="utf-8")

    def assert_hidden_during_agents(self, row, *phases):
        directory = self.directory(row)
        for phase in phases:
            output = (directory / f"{phase}.stdout").read_text(encoding="utf-8")
            self.assertIn("Hidden tests are absent from this workspace.", output)
        self.assertFalse((Path(row["workspace"]) / "hidden_tests").exists())
        test_output = (directory / "test.stderr").read_text(encoding="utf-8")
        self.assertIn("Ran 2 tests", test_output)

    def test_solo_and_review_approve_share_a_clone_without_upstream_history(self):
        solo, = self.run_workflow("solo")
        review, = self.run_workflow("review")
        self.assertTrue(solo["hidden_pass"])
        self.assertTrue(solo["claimed_done"])
        self.assertIsNone(solo["reviewer"])
        self.assertIsNone(solo["reviewer_verdict"])
        self.assertIsNone(solo["tokens"])
        self.assertIsNone(solo["cost_usd"])
        self.assertIsNone(solo["phase_seconds"]["reviewer"])
        self.assertTrue(review["hidden_pass"])
        self.assertEqual(review["reviewer_verdict"], "APPROVE")
        self.assertFalse(review["revised"])
        self.assertEqual(set(review["agent_calls"]), {"primary", "reviewer"})
        self.assert_hidden_during_agents(solo, "primary")
        self.assert_hidden_during_agents(review, "primary", "reviewer")
        self.assertEqual(solo["base_commit"], review["base_commit"])
        self.assertEqual(solo["local_base_commit"], review["local_base_commit"])
        self.assertNotEqual(solo["base_commit"], solo["local_base_commit"])
        self.assertNotEqual(solo["workspace"], review["workspace"])
        for row in (solo, review):
            directory = self.directory(row)
            workspace = Path(row["workspace"])
            self.assertEqual(workspace, self.work_root / row["run_id"] / "ws")
            self.assertFalse(workspace.is_relative_to(self.tool))
            self.assertFalse((directory / "ws").exists())
            self.assertFalse((workspace / "later.txt").exists())
            self.assertTrue((workspace / ".git").is_dir())
            self.assertTrue((workspace / ".venv" / "bin" / "python").exists())
            self.assertEqual(command("git", "log", "--all", "--format=%H %s", cwd=workspace).strip(),
                             f"{row['local_base_commit']} base")
            self.assertEqual(command("git", "log", "-1", "--format=%an <%ae> %at %ct", cwd=workspace).strip(),
                             "agent-review <agent-review@example.org> 946684800 946684800")
            self.assertEqual(command("git", "remote", cwd=workspace), "")
            self.assertEqual(command("git", "ls-files", "fixture-data", cwd=workspace).strip(), "fixture-data")
            self.assertEqual((workspace / "fixture-link").readlink(), Path("fixture-script"))
            self.assertTrue(os.access(workspace / "fixture-script", os.X_OK))
            upstream = subprocess.run(["git", "cat-file", "-e", row["base_commit"]], cwd=workspace,
                                      capture_output=True, timeout=30)
            self.assertNotEqual(upstream.returncode, 0)
            self.assertEqual(command("git", "diff", "--cached", "--name-only", cwd=workspace), "")
            self.assertIn("Fake edit diagnostics.", (directory / "primary.stderr").read_text(encoding="utf-8"))
            self.assertNotIn("hidden_tests", (directory / "diff-final.diff").read_text(encoding="utf-8"))
        self.assertTrue((self.directory(solo) / "clone.stdout").exists())
        self.assertFalse((self.directory(review) / "clone.stdout").exists())
        self.assertEqual(len(list((self.tool / "runs" / ".repo-cache").glob("*.git"))), 1)

    def test_default_workspace_is_under_the_system_temp_directory(self):
        temp_root = self.temp / "system-tmp"
        temp_root.mkdir()
        row, = self.run_workflow("solo", AGENT_REVIEW_WORKDIR="", TMPDIR=str(temp_root))
        self.assertTrue(row["hidden_pass"])
        self.assertEqual(Path(row["workspace"]), temp_root / "agent-review-ws" / row["run_id"] / "ws")

    def test_workspace_root_cannot_point_into_the_tool_directory(self):
        inside_tool = self.temp / "workspace-link"
        inside_tool.symlink_to(self.tool, target_is_directory=True)
        result = subprocess.run([sys.executable, "run.py", "--task", "example", "--workflow", "solo",
                                 "--primary", "fake"], cwd=self.tool, capture_output=True, text=True, timeout=30,
                                env=fake_env(AGENT_REVIEW_WORKDIR=str(inside_tool)))
        self.assertEqual(result.returncode, 2)
        self.assertIn("must be outside the experiment directory", result.stderr)
        self.assertFalse(self.results.exists())

    def test_clean_codex_home_is_private_per_call_and_removed_afterward(self):
        real_home = self.temp / "original-codex"
        real_home.mkdir()
        auth = real_home / "auth.json"
        auth.write_text('{"fixture": true}', encoding="utf-8")
        (real_home / "AGENTS.md").write_text("Personal instructions", encoding="utf-8")
        (real_home / "config.toml").write_text("[hooks]\n", encoding="utf-8")
        config = self.tool / "agents.toml"
        with config.open("a", encoding="utf-8") as handle:
            handle.write('\n[fake.env]\nCODEX_HOME = "{clean_codex_home}"\nFAKE_EXPANDED_WORKSPACE = "{workspace}"\n')
        task = self.tool / "tasks" / "example" / "task.toml"
        source = task.read_text(encoding="utf-8")
        task.write_text(source.replace("Keep the public", f"Fixture path to redact: {self.tool}.\nKeep the public"),
                        encoding="utf-8")
        row, = self.run_workflow("review", FAKE_PRIMARY="false_done", FAKE_REVIEWER="changes",
                                 CODEX_HOME=str(real_home), FAKE_EXPECT_AUTH=str(auth))
        self.assertTrue(row["hidden_pass"])
        self.assertTrue(row["revised"])
        homes = []
        for stage in ("primary", "reviewer", "revision"):
            stdout = (self.directory(row) / f"{stage}.stdout").read_text(encoding="utf-8")
            line, = [line for line in stdout.splitlines() if line.startswith("Clean home: ")]
            home = Path(line.removeprefix("Clean home: "))
            self.assertFalse(home.exists())
            homes.append(home)
        self.assertEqual(len(set(homes)), 3)
        self.assertEqual(auth.read_text(encoding="utf-8"), '{"fixture": true}')
        self.assertTrue((real_home / "AGENTS.md").is_file())
        self.assertTrue((real_home / "config.toml").is_file())

        default_home = self.temp / "home" / ".codex"
        default_home.mkdir(parents=True)
        default_auth = default_home / "auth.json"
        default_auth.write_text('{"fixture": true}', encoding="utf-8")
        failed, = self.run_workflow("solo", HOME=str(default_home.parent), FAKE_EXPECT_AUTH=str(default_auth),
                                    FAKE_PRIMARY="exit")
        self.assertTrue(failed["hidden_pass"])
        self.assertEqual(failed["agent_calls"]["primary"]["exit_code"], 7)
        stdout = (self.directory(failed) / "primary.stdout").read_text(encoding="utf-8")
        line, = [line for line in stdout.splitlines() if line.startswith("Clean home: ")]
        self.assertFalse(Path(line.removeprefix("Clean home: ")).exists())
        self.assertTrue(default_auth.is_file())

    def test_review_changes_triggers_one_revision(self):
        row, = self.run_workflow("review", FAKE_PRIMARY="false_done", FAKE_REVIEWER="changes")
        self.assertEqual(row["reviewer_verdict"], "CHANGES")
        self.assertTrue(row["revised"])
        self.assertTrue(row["hidden_pass"])
        self.assertFalse(row["false_done"])
        self.assertEqual(set(row["agent_calls"]), {"primary", "reviewer", "revision"})
        self.assert_hidden_during_agents(row, "primary", "reviewer", "revision")
        directory = self.directory(row)
        self.assertIn("+    return left - right", (directory / "diff-primary.diff").read_text(encoding="utf-8"))
        self.assertIn("+    return left + right", (directory / "diff-final.diff").read_text(encoding="utf-8"))

    def test_final_edit_claim_controls_false_done(self):
        claimed, = self.run_workflow("solo", FAKE_PRIMARY="false_done")
        revised, = self.run_workflow("review", FAKE_PRIMARY="false_done", FAKE_REVIEWER="changes",
                                     FAKE_REVISION="wrong")
        self.assertTrue(claimed["claimed_done"])
        self.assertFalse(claimed["hidden_pass"])
        self.assertTrue(claimed["false_done"])
        self.assertTrue(revised["revised"])
        self.assertFalse(revised["claimed_done"])
        self.assertFalse(revised["hidden_pass"])
        self.assertFalse(revised["false_done"])

    def test_timeout_and_nonzero_exit_are_scored_without_stopping_repeats(self):
        task = self.tool / "tasks" / "example" / "task.toml"
        task.write_text(task.read_text(encoding="utf-8").replace("timeout = 15", "timeout = 1"), encoding="utf-8")
        rows = self.run_workflow("review", repeat=2, FAKE_PRIMARY="timeout", FAKE_REVIEWER="exit")
        self.assertEqual([row["repeat"] for row in rows], [1, 2])
        for row in rows:
            self.assertTrue(row["hidden_pass"])
            self.assertFalse(row["claimed_done"])
            self.assertFalse(row["revised"])
            self.assertIsNone(row["reviewer_verdict"])
            self.assertTrue(row["agent_calls"]["primary"]["timed_out"])
            self.assertLess(row["agent_calls"]["primary"]["exit_code"], 0)
            self.assertEqual(row["agent_calls"]["reviewer"]["exit_code"], 8)
            self.assertFalse(row["agent_calls"]["reviewer"]["timed_out"])
            self.assert_hidden_during_agents(row, "primary", "reviewer")

    def test_scoring_copies_the_workspace_and_clears_all_pytest_variables(self):
        setup = (
            "import sys, sysconfig; from pathlib import Path; "
            "package = Path('editable-src'); package.mkdir(); "
            "(package / 'scoring_import.py').write_text('MARKER = False\\n'); "
            "Path(sysconfig.get_path('purelib'), 'fixture.pth').write_text(str(package.resolve()) + '\\n'); "
            "script = Path('.venv/bin/fixture-check'); "
            "script.write_text('#!' + sys.executable + '\\n' + "
            "'import os, sys\\nfrom pathlib import Path\\nimport scoring_import\\n' + "
            "'assert not any(key.startswith(\"PYTEST_\") for key in os.environ)\\n' + "
            "'assert Path(sys.prefix) == Path.cwd() / \".venv\"\\n' + "
            "'assert scoring_import.MARKER\\nprint(os.getcwd())\\n'); script.chmod(0o755)"
        )
        self.set_task_field("setup", ["python3 -m venv --without-pip .venv", 'ln -s "$PWD/tests" local-tests',
                                      f".venv/bin/python -c {shlex.quote(setup)}"])
        self.set_task_field("test_cmd", " && ".join([
            "test -L fixture-link", "test -L local-tests", "cp hidden_tests/test_calculator.py local-tests/test_calculator.py",
            "printf 'MARKER = True\\n' > editable-src/scoring_import.py", ".venv/bin/fixture-check",
            ".venv/bin/python -m unittest discover -s tests",
        ]))
        row, = self.run_workflow("solo", PYTEST_ADDOPTS="-k does_not_exist", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
                                 PYTEST_CUSTOM_FIXTURE="present")
        directory = self.directory(row)
        self.assertTrue(row["hidden_pass"], (directory / "test.stderr").read_text(encoding="utf-8"))
        self.assert_hidden_during_agents(row, "primary")
        retained = Path(row["workspace"])
        snapshot = Path((directory / "test.stdout").read_text(encoding="utf-8").strip())
        self.assertNotEqual(snapshot, retained)
        self.assertFalse(snapshot.parent.exists())
        self.assertEqual((retained / "local-tests").readlink(), retained / "tests")
        self.assertEqual((retained / "tests" / "test_calculator.py").read_text(), "# Original public tests.\n")
        self.assertEqual((retained / "editable-src" / "scoring_import.py").read_text(), "MARKER = False\n")

    def test_rescore_selected_and_all_back_up_results_and_skip_missing_workspaces(self):
        first, second = self.run_workflow("solo", repeat=2)
        self.assertTrue(first["hidden_pass"] and second["hidden_pass"])
        first_id, second_id = first["run_id"], second["run_id"]
        original_fingerprint = first.pop("workspace_fingerprint")
        original_scoring = first.pop("scoring_id")
        self.results.write_text("".join(json.dumps(row) + "\n" for row in (first, second)), encoding="utf-8")
        original = self.results.read_bytes()
        patch = self.directory(first) / "diff-final.diff"
        patch.write_bytes(re.sub(rb"(?m)^index ([0-9a-f]+)\.\.([0-9a-f]+)", b"index aaaaaaa..bbbbbbb",
                                 patch.read_bytes()))
        self.set_task_field("test_cmd", "cp hidden_tests/test_calculator.py tests/test_calculator.py && exit 13")
        selected = subprocess.run([sys.executable, "rescore.py", first_id, "unknown"], cwd=self.tool,
                                  capture_output=True, text=True, timeout=30, check=True)
        self.assertIn(f"{first_id}: FAIL", selected.stdout)
        self.assertIn("Skipping unknown: unknown run ID", selected.stderr)
        backup = self.results.with_name("runs.jsonl.bak")
        self.assertEqual(backup.read_bytes(), original)
        selected_bytes = self.results.read_bytes()
        rescored, unchanged = [json.loads(line) for line in selected_bytes.splitlines()]
        self.assertEqual(unchanged, second)
        self.assertFalse(rescored["hidden_pass"])
        self.assertTrue(rescored["false_done"])
        self.assertEqual(rescored["test"]["exit_code"], 13)
        self.assertEqual(rescored["workspace_fingerprint"], original_fingerprint)
        self.assertNotEqual(rescored["scoring_id"], original_scoring)
        rescored_fields = ("hidden_pass", "false_done", "test", "rescored_at", "workspace_fingerprint", "scoring_id")
        self.assertEqual(first | {key: rescored[key] for key in rescored_fields}, rescored)
        self.assertTrue((self.directory(first) / "rescore" / rescored["rescored_at"] / "test.stderr").is_file())
        self.assertIn("Ran 2 tests", (self.directory(first) / "test.stderr").read_text())
        workspace = Path(first["workspace"])
        self.assertEqual((workspace / "tests" / "test_calculator.py").read_text(), "# Original public tests.\n")
        self.assertFalse((workspace / "hidden_tests").exists())
        for directory in (workspace / ".venv", workspace / "tests" / "__pycache__", workspace / ".pytest_cache"):
            directory.mkdir(exist_ok=True)
            (directory / "new-cache-file").write_text("Ignored by fingerprint.")

        missing = Path(second["workspace"])
        missing.rename(missing.with_name("moved-workspace"))
        self.set_task_field("test_cmd", ".venv/bin/python -m unittest discover -s hidden_tests")
        all_runs = subprocess.run([sys.executable, "rescore.py", "--all"], cwd=self.tool, capture_output=True,
                                  text=True, timeout=30, check=True)
        self.assertIn(f"{first_id}: PASS", all_runs.stdout)
        self.assertIn(f"Skipping {second_id}: retained workspace is missing", all_runs.stderr)
        self.assertEqual(backup.read_bytes(), selected_bytes)
        updated, still_unchanged = [json.loads(line) for line in self.results.read_bytes().splitlines()]
        self.assertEqual(still_unchanged, second)
        self.assertTrue(updated["hidden_pass"])
        self.assertFalse(updated["false_done"])
        self.assertEqual(updated["scoring_id"], original_scoring)
        self.assertNotEqual(updated["rescored_at"], rescored["rescored_at"])

    def test_scoring_rejects_an_external_tests_directory_or_file(self):
        external = self.temp / "outside"
        external.mkdir()
        target = external / "test_calculator.py"
        target.write_text("Keep external contents.\n")
        setup = ["python3 -m venv --without-pip .venv"]
        self.set_task_field("test_cmd", "cp hidden_tests/test_calculator.py tests/test_calculator.py")
        for existing, destination in (("tests", external), ("tests/test_calculator.py", target)):
            with self.subTest(existing=existing):
                self.set_task_field("setup", [*setup, f"mv {existing} saved-tests",
                                              f"ln -s {shlex.quote(str(destination))} {existing}"])
                row, = self.run_workflow("solo")
                self.assertFalse(row["hidden_pass"])
                self.assertIsNone(row["test"])
                self.assertTrue(any(f"{existing} points outside the scoring copy" in error for error in row["errors"]))
                self.assertEqual(target.read_text(), "Keep external contents.\n")
                output = command(sys.executable, "rescore.py", row["run_id"], cwd=self.tool)
                self.assertIn(f"{row['run_id']}: FAIL", output)
                rescored = json.loads(self.results.read_text().splitlines()[-1])
                self.assertFalse(rescored["hidden_pass"])
                self.assertIn("points outside the scoring copy", rescored["errors"][-1])
                self.assertEqual(target.read_text(), "Keep external contents.\n")

    def test_rescore_rejects_changed_tracked_and_untracked_files(self):
        self.set_task_field("setup", ["python3 -m venv --without-pip .venv",
                                      "printf 'implementation.py text eol=lf\\n' > .gitattributes"])
        fresh, legacy = self.run_workflow("solo", repeat=2)
        legacy.pop("workspace_fingerprint")
        original = "".join(json.dumps(row) + "\n" for row in (fresh, legacy))
        self.results.write_text(original, encoding="utf-8")
        implementation = Path(fresh["workspace"]) / "implementation.py"
        implementation.write_bytes(implementation.read_bytes().replace(b"\n", b"\r\n"))
        with (Path(legacy["workspace"]) / "calculator.py").open("a") as changed:
            changed.write("# Changed tracked file.\n")
        result = subprocess.run([sys.executable, "rescore.py", "--all"], cwd=self.tool, capture_output=True,
                                text=True, timeout=30, check=True)
        self.assertIn(f"Skipping {fresh['run_id']}: workspace fingerprint changed", result.stderr)
        self.assertIn(f"Skipping {legacy['run_id']}: workspace differs from saved diff-final.diff", result.stderr)
        snapshot_patch, = (self.directory(fresh) / "rescore").glob("*/diff-snapshot.diff")
        self.assertEqual(snapshot_patch.read_bytes(), (self.directory(fresh) / "diff-final.diff").read_bytes())
        self.assertEqual(self.results.read_text(encoding="utf-8"), original)
        self.assertFalse(self.results.with_name("runs.jsonl.bak").exists())

    def test_report_aggregates_rates_medians_and_known_usage(self):
        data = [
            ("one", "solo", "codex", None, True, False, None, 2, 10, None),
            ("one", "solo", "codex", None, False, True, None, 4, None, None),
            ("one", "review", "codex", "claude", True, False, "CHANGES", 9, 20, 0.1),
            ("one", "review", "codex", "claude", False, False, "APPROVE", 3, 5, 0.2),
            ("two", "review", "codex", "claude", False, True, None, 12, 0, 0),
            ("two", "solo", "codex", None, True, False, None, 7, None, None),
            ("one", "review", "codex", "fake", True, False, "APPROVE", 1, None, None),
            ("one", "review", "fake", "claude", False, True, "CHANGES", 2, None, None),
        ]
        fields = ("task", "workflow", "primary", "reviewer", "hidden_pass", "false_done", "reviewer_verdict", "total_seconds",
                  "tokens", "cost_usd")
        records = [dict(zip(fields, row)) for row in data]
        records.append(records[2] | {"scoring_id": "0123456789ab"})
        self.results.write_text("\n".join(json.dumps(row) for row in records) + "\n", encoding="utf-8")
        report = command(sys.executable, "report.py", cwd=self.tool)
        self.assertIn("| one | solo | codex | N/A | legacy | 2 | 50.0% | 50.0% | N/A | 3.00 | 10 | N/A |", report)
        self.assertIn("| one | review | codex | claude | legacy | 2 | 50.0% | 0.0% | 50.0% | 6.00 | 25 | 0.3 |", report)
        self.assertIn("| one | review | codex | claude | 0123456789ab | 1 | 100.0% | 0.0% | 100.0% | 9.00", report)
        self.assertIn("| two | review | codex | claude | legacy | 1 | 0.0% | 100.0% | N/A | 12.00 | 0 | 0 |", report)
        self.assertIn("| two | solo | codex | N/A | legacy | 1 | 100.0% | 0.0% | N/A | 7.00 | N/A | N/A |", report)
        self.assertIn("\n| review | codex | claude | legacy | 3 | 33.3% | 33.3% | 50.0% | 9.00 | 25 | 0.3 |", report)
        self.assertIn("\n| review | codex | claude | 0123456789ab | 1 | 100.0% | 0.0% | 100.0% | 9.00", report)
        self.assertIn("\n| review | codex | fake | legacy | 1 | 100.0% | 0.0% | 0.0% | 1.00 | N/A | N/A |", report)
        self.assertIn("\n| review | fake | claude | legacy | 1 | 0.0% | 100.0% | 100.0% | 2.00 | N/A | N/A |", report)
        self.assertIn("\n| solo | codex | N/A | legacy | 3 | 66.7% | 33.3% | N/A | 4.00 | 10 | N/A |", report)


class OutputAndConfigTests(unittest.TestCase):
    def test_scoring_id_changes_with_the_hidden_file_path_and_contents(self):
        with tempfile.TemporaryDirectory() as temporary:
            hidden = Path(temporary)
            task = Task("example", "base", "prompt", [], "test", 10, hidden)
            source = hidden / "original"
            source.write_bytes(b"first content\0")
            original = scoring_id(task)
            self.assertRegex(original, r"^[0-9a-f]{12}$")
            self.assertEqual(scoring_id(task), original)
            source.write_bytes(b"second content\0")
            self.assertNotEqual(scoring_id(task), original)
            source.write_bytes(b"first content\0")
            source.rename(hidden / "renamed")
            self.assertNotEqual(scoring_id(task), original)

    def test_codex_uses_last_agent_message_and_avoids_double_counting_cache(self):
        output = "\n".join([
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "STATUS: NOT DONE"}}),
            "Diagnostic outside JSON",
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Fixed.\nSTATUS: DONE\n"}}),
            json.dumps({"type": "item.completed", "item": {"type": "command_execution", "text": "STATUS: NOT DONE"}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 9, "cached_input_tokens": 3, "output_tokens": 2}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 4, "output_tokens": 1}}),
        ])
        parsed = parse_output(output, "codex_jsonl")
        self.assertEqual(parsed.last_line(), "STATUS: DONE")
        self.assertEqual(parsed.tokens, 16)
        self.assertIsNone(parsed.cost_usd)

    def test_claude_parses_cache_tokens_cost_and_final_line(self):
        output = json.dumps({"result": "Reviewed.\nVERDICT: APPROVE", "total_cost_usd": 0.018,
                             "usage": {"input_tokens": 3, "output_tokens": 4, "cache_read_input_tokens": 9,
                                       "cache_creation_input_tokens": 2}})
        parsed = parse_output(output, "claude_json")
        self.assertEqual(parsed.last_line(), "VERDICT: APPROVE")
        self.assertEqual(parsed.tokens, 18)
        self.assertEqual(parsed.cost_usd, 0.018)
        self.assertIsNone(parse_output("Unexpected output", "claude_json").tokens)

    def test_python_310_toml_fallback_handles_example_and_supported_values(self):
        for path in (TOOL / "agents.toml", TOOL / "tasks" / "example" / "task.toml"):
            source = path.read_text(encoding="utf-8")
            parsed = parse_subset(source)
            if tomllib:
                self.assertEqual(parsed, tomllib.loads(source))
            self.assertTrue(parsed)
        parsed = parse_subset('[agent-name]\nargs = ["#",\n # comment\n\'a\\b\', "",]\n'
                              'prompt = """\nHello \\   \n    \\u03A9\n"""\ntimeout = 2.5 # seconds\n')
        self.assertEqual(parsed, {"agent-name": {"args": ["#", "a\\b", ""], "prompt": "Hello Ω\n", "timeout": 2.5}})


if __name__ == "__main__":
    unittest.main()
