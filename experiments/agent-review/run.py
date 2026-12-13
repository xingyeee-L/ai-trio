#!/usr/bin/env python3
"""Run solo or reviewed maintenance tasks and save their hidden-test scores."""

import argparse
import fcntl
import hashlib
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from agent_output import parse_output, sum_known
from config_toml import load
from run_results import append_run


ROOT = Path(__file__).resolve().parent
TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
PLACEHOLDER = re.compile(r"\{(python|tool_dir|workspace|clean_codex_home)\}")
BASE_DATE = "2000-01-01T00:00:00+00:00"
FINGERPRINT_EXCLUDES = (".venv", "__pycache__", ".pytest_cache")
PHASES = ("workspace", "setup", "primary", "reviewer", "revision", "diff", "hidden_copy", "test")
STATUS_INSTRUCTIONS = "End your final response with exactly STATUS: DONE or STATUS: NOT DONE on its own line."


@dataclass(frozen=True)
class Task:
    repo: str
    base_commit: str
    prompt: str
    setup: list[str]
    test_cmd: str
    timeout: float
    hidden_tests: Path


@dataclass(frozen=True)
class ProcessResult:
    exit_code: int | None
    timed_out: bool
    seconds: float

    @property
    def passed(self):
        return self.exit_code == 0 and not self.timed_out


class PhaseError(Exception):
    pass


class UnsafeScoringPath(PhaseError):
    pass


def required_text(config, key):
    value = config.get(key)
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ValueError(f"{key} must be a non-empty string")
    return value


def command_list(value):
    return isinstance(value, list) and all(isinstance(item, str) and "\0" not in item for item in value)


def load_task(task_id):
    if not TASK_ID.fullmatch(task_id):
        raise ValueError("Invalid task ID")
    directory = ROOT / "tasks" / task_id
    config = load(directory / "task.toml")
    repo = required_text(config, "repo")
    if not re.match(r"^[^/]+:", repo):
        repo = str((directory / Path(repo).expanduser()).resolve())
    timeout = config.get("timeout")
    if type(timeout) not in (int, float) or timeout <= 0 or not math.isfinite(timeout):
        raise ValueError("timeout must be a positive number of seconds")
    setup = config.get("setup")
    if not command_list(setup):
        raise ValueError("setup must be an array of shell commands")
    hidden_tests = directory / "hidden_tests"
    if not hidden_tests.is_dir():
        raise ValueError(f"Missing hidden tests directory: {hidden_tests}")
    return Task(repo, required_text(config, "base_commit"), required_text(config, "prompt"), setup,
                required_text(config, "test_cmd"), timeout, hidden_tests)


def load_agent(config, name):
    agent = config.get(name)
    if not isinstance(agent, dict):
        raise ValueError(f"Unknown agent: {name}")
    for mode in ("edit", "review"):
        argv = agent.get(mode)
        if not command_list(argv) or not argv or not argv[0]:
            raise ValueError(f"{name}.{mode} must be a non-empty array of command arguments")
    if agent.get("usage") not in ("text", "codex_jsonl", "claude_json"):
        raise ValueError(f"Unknown usage format for {name}")
    environment = agent.get("env", {})
    if not isinstance(environment, dict) or any(
        not ENV_NAME.fullmatch(key) or not isinstance(value, str) or "\0" in value
        for key, value in environment.items()
    ):
        raise ValueError(f"{name}.env must be a table of environment variable names and string values")
    return agent


def execute(argv, cwd, timeout, log, *, prompt=None, env=None, suffix=".stdout", stdout_path=None):
    """Keep raw output on disk and stop subprocesses in the command's process group."""
    start = time.monotonic()
    stdout_path = stdout_path if stdout_path is not None else log.with_suffix(suffix)
    with stdout_path.open("wb") as stdout, log.with_suffix(".stderr").open("wb") as stderr:
        try:
            process = subprocess.Popen(
                argv, cwd=cwd, env=env, start_new_session=True, stdout=stdout, stderr=stderr,
                stdin=subprocess.PIPE if prompt is not None else subprocess.DEVNULL,
            )
        except (OSError, ValueError) as exc:
            stderr.write(f"Could not start command: {exc}\n".encode("utf-8", errors="replace"))
            return ProcessResult(None, False, time.monotonic() - start)
        timed_out = False
        try:
            process.communicate(prompt.encode("utf-8") if prompt is not None else None, timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
            if process.stdin is not None:
                process.stdin.close()
    return ProcessResult(process.returncode, timed_out, time.monotonic() - start)


def read_output(path):
    return path.read_text(encoding="utf-8", errors="replace")


def check(result, name):
    if not result.passed:
        if result.timed_out:
            reason = "timed out"
        elif result.exit_code is None:
            reason = "could not start"
        else:
            reason = f"exited with code {result.exit_code}"
        raise PhaseError(f"{name} {reason}")


def workspace_root():
    override = os.environ.get("AGENT_REVIEW_WORKDIR")
    root = Path(override).expanduser() if override else Path(tempfile.gettempdir()) / "agent-review-ws"
    root = root.resolve()
    if root.is_relative_to(ROOT):
        raise ValueError("AGENT_REVIEW_WORKDIR must be outside the experiment directory")
    return root


def workspace_environment(directory):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_") and key != "OLDPWD"}
    return env | {
        "PWD": str(directory), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ATTR_NOSYSTEM": "1",
    }


def extract_archive(path, workspace):
    with tarfile.open(path, "r:") as archive:
        for member in archive:
            relative = PurePosixPath(member.name)
            if (relative.is_absolute() or not relative.parts or ".." in relative.parts
                    or relative.parts[0].casefold() == ".git"):
                raise PhaseError(f"Unexpected path in Git archive: {member.name}")
            target = workspace.joinpath(*relative.parts)
            if target.parent.resolve() != target.parent or target.is_symlink():
                raise PhaseError(f"Unexpected link in Git archive path: {member.name}")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.issym():
                target.parent.mkdir(parents=True, exist_ok=True)
                target.symlink_to(member.linkname)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.extractfile(member) as source, target.open("xb") as destination:
                    shutil.copyfileobj(source, destination)
                target.chmod(0o755 if member.mode & 0o111 else 0o644)
            else:
                raise PhaseError(f"Unexpected entry in Git archive: {member.name}")


def workspace_for(task, run_dir, workspace):
    cache = ROOT / "runs" / ".repo-cache"
    cache.mkdir(exist_ok=True)
    key = hashlib.sha256(task.repo.encode("utf-8")).hexdigest()
    repository = cache / f"{key}.git"
    with (cache / f"{key}.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not repository.exists():
            with tempfile.TemporaryDirectory(dir=cache) as temp:
                clone = Path(temp) / "repository.git"
                check(execute(["git", "clone", "--mirror", "--", task.repo, str(clone)], ROOT,
                              task.timeout, run_dir / "clone"), "Git clone")
                clone.rename(repository)
    cache_env = workspace_environment(repository)
    check(execute(["git", "rev-parse", "--verify", "--end-of-options", f"{task.base_commit}^{{commit}}"],
                  repository, task.timeout, run_dir / "base", env=cache_env), "Base commit lookup")
    upstream_base = read_output(run_dir / "base.stdout").strip()
    workspace.parent.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    workspace.parent.mkdir(mode=0o700)
    workspace.mkdir()
    with tempfile.TemporaryDirectory(dir=run_dir) as temporary:
        archive = Path(temporary) / "base.tar"
        check(execute(["git", "archive", "--format=tar", upstream_base], repository, task.timeout,
                      run_dir / "archive", env=cache_env, stdout_path=archive), "Base archive export")
        try:
            extract_archive(archive, workspace)
        except tarfile.TarError as exc:
            raise PhaseError(f"Could not extract the base archive: {exc}") from exc

    env = workspace_environment(workspace) | {
        "GIT_AUTHOR_NAME": "agent-review", "GIT_COMMITTER_NAME": "agent-review",
        "GIT_AUTHOR_EMAIL": "agent-review@example.org", "GIT_COMMITTER_EMAIL": "agent-review@example.org",
        "GIT_AUTHOR_DATE": BASE_DATE, "GIT_COMMITTER_DATE": BASE_DATE,
    }
    check(execute(["git", "-c", "init.defaultBranch=main", "init", "--quiet", "--template="],
                  workspace, task.timeout, run_dir / "init", env=env), "Workspace Git initialization")
    check(execute(["git", "add", "--all", "--force", "--", "."], workspace, task.timeout,
                  run_dir / "base-stage", env=env), "Base staging")
    check(execute(["git", "commit", "--quiet", "--allow-empty", "--no-gpg-sign", "-m", "base"],
                  workspace, task.timeout, run_dir / "base-commit", env=env), "Local base commit")
    check(execute(["git", "rev-parse", "HEAD"], workspace, task.timeout, run_dir / "local-base", env=env),
          "Local base lookup")
    return upstream_base, read_output(run_dir / "local-base.stdout").strip()


def hash_part(digest, data):
    digest.update(len(data).to_bytes(8, "big"))
    digest.update(data)


def scoring_files(directory, ancestors=frozenset()):
    resolved = directory.resolve()
    if resolved in ancestors:
        raise PhaseError(f"Circular link in hidden tests: {directory}")
    for path in sorted(directory.iterdir()):
        if path.is_dir():
            yield from scoring_files(path, ancestors | {resolved})
        elif path.is_file():
            yield path
        else:
            raise PhaseError(f"Unsupported file in hidden tests: {path}")


def scoring_id(task):
    digest = hashlib.sha256()
    hash_part(digest, task.test_cmd.encode("utf-8"))
    for path in scoring_files(task.hidden_tests):
        hash_part(digest, os.fsencode(path.relative_to(task.hidden_tests).as_posix()))
        hash_part(digest, path.read_bytes())
    return digest.hexdigest()[:12]


def capture_diff(workspace, base, run_dir, name, timeout, *, fingerprint=False):
    """Use a scratch index to capture the submitted tree without changing the agent's index."""
    with tempfile.TemporaryDirectory(dir=run_dir) as temp:
        env = workspace_environment(workspace) | {"GIT_INDEX_FILE": str(Path(temp) / "index")}
        excludes = Path(temp) / "excludes"
        excludes.write_text("".join(f"{part}/\n" for part in FINGERPRINT_EXCLUDES), encoding="utf-8")
        git = ["git", "-c", f"core.excludesFile={excludes}"]
        check(execute(["git", "read-tree", base], workspace, timeout, run_dir / f"{name}-index", env=env),
              "Diff index initialization")
        untracked = Path(temp) / "untracked"
        if fingerprint:
            check(execute([*git, "ls-files", "--others", "--exclude-standard", "-z"], workspace, timeout,
                          run_dir / f"{name}-untracked", env=env, stdout_path=untracked), "Untracked file listing")
        check(execute([*git, "add", "--all", "--", "."],
                      workspace, timeout, run_dir / f"{name}-stage", env=env), "Diff staging")
        pathspecs = [f":(exclude,glob)**/{part}{suffix}"
                     for part in FINGERPRINT_EXCLUDES for suffix in ("", "/**")]
        check(execute(["git", "diff", "--cached", "--no-color", "--no-ext-diff", "--no-textconv", "--binary",
                       base, "--", *pathspecs],
                      workspace, timeout, run_dir / f"diff-{name}", env=env, suffix=".diff"), "Git diff")
        patch = run_dir / f"diff-{name}.diff"
        if not fingerprint:
            return patch, None
        digest = hashlib.sha256()
        hash_part(digest, patch.read_bytes())
        for raw in sorted(filter(None, untracked.read_bytes().split(b"\0"))):
            relative = Path(os.fsdecode(raw))
            if any(part in FINGERPRINT_EXCLUDES for part in relative.parts):
                continue
            path = workspace / relative
            hash_part(digest, raw)
            hash_part(digest, os.fsencode(path.readlink()) if path.is_symlink() else path.read_bytes())
        return patch, digest.hexdigest()


def without_git_index_lines(patch):
    return re.sub(rb"^index [0-9a-f]+\.\.[0-9a-f]+(?: [0-7]+)?\r?\n", b"", patch, flags=re.MULTILINE)


def call_agent(agent, mode, prompt, stage, workspace, run_dir, task, record):
    overrides = agent.get("env", {})
    replacements = {"python": sys.executable, "tool_dir": str(ROOT), "workspace": str(workspace)}
    with ExitStack() as stack:
        if any("{clean_codex_home}" in value for value in [*agent[mode], *overrides.values()]):
            clean_home = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix=".codex-home-", dir=workspace.parent)))
            clean_home.chmod(0o700)
            real_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().absolute()
            auth = real_home / "auth.json"
            if auth.is_file():
                (clean_home / "auth.json").symlink_to(auth)
            replacements["clean_codex_home"] = str(clean_home)

        def expand(value):
            return PLACEHOLDER.sub(lambda match: replacements[match[1]], value)

        argv = [expand(arg) for arg in agent[mode]]
        env = workspace_environment(workspace) | {key: expand(value) for key, value in overrides.items()}
        process = execute(argv, workspace, task.timeout, run_dir / stage, env=env,
                          prompt=prompt.replace(str(ROOT), "[experiment directory]"))
    output = parse_output(read_output(run_dir / f"{stage}.stdout"), agent["usage"])
    record["phase_seconds"][stage] = process.seconds
    record["agent_calls"][stage] = asdict(process) | {"tokens": output.tokens, "cost_usd": output.cost_usd}
    return output, process


def run_agents(task, primary, reviewer, workspace, base, run_dir, record):
    edit_prompt = f"Implement the following maintenance task in the current repository.\n\n{task.prompt}\n\n{STATUS_INSTRUCTIONS}\n"
    output, _ = call_agent(primary, "edit", edit_prompt, "primary", workspace, run_dir, task, record)
    record["claimed_done"] = output.last_line() == "STATUS: DONE"

    def save_diff(name, *, fingerprint=False):
        start = time.monotonic()
        try:
            return capture_diff(workspace, base, run_dir, name, task.timeout, fingerprint=fingerprint)
        finally:
            record["phase_seconds"]["diff"] += time.monotonic() - start

    try:
        initial_diff, _ = save_diff("primary")
    except (OSError, PhaseError) as exc:
        record["errors"].append(f"primary diff: {exc}")
        initial_diff = None
    if reviewer is not None:
        patch = read_output(initial_diff) if initial_diff else "[Diff capture failed. Inspect the workspace directly.]"
        review_prompt = (
            "Review the changes for the maintenance task below. You are read-only. Do not edit files.\n"
            "Explain issues requiring changes in your response. End with exactly VERDICT: APPROVE or "
            "VERDICT: CHANGES on its own line.\n\n"
            f"Task:\n{task.prompt}\n\nGit diff from the base commit:\n{patch}\n"
        )
        review, process = call_agent(reviewer, "review", review_prompt, "reviewer", workspace, run_dir, task, record)
        verdict = review.last_line()
        if process.passed and verdict in ("VERDICT: APPROVE", "VERDICT: CHANGES"):
            record["reviewer_verdict"] = verdict.removeprefix("VERDICT: ")
        if record["reviewer_verdict"] == "CHANGES":
            record["revised"] = True
            revision_prompt = (
                f"{edit_prompt}\nRevise your existing changes once in response to the review below.\n\n"
                f"Your first response:\n{output.response}\n\nReview feedback:\n{review.response}\n\n{STATUS_INSTRUCTIONS}\n"
            )
            output, _ = call_agent(primary, "edit", revision_prompt, "revision", workspace, run_dir, task, record)
            record["claimed_done"] = output.last_line() == "STATUS: DONE"
    _, record["workspace_fingerprint"] = save_diff("final", fingerprint=True)


def relocate_scoring_paths(workspace, snapshot):
    """Keep workspace links and editable Python installations inside the copy."""
    original = re.compile(re.escape(os.fsencode(workspace)) + rb"(?=$|[/\s'\"])")
    replacement = os.fsencode(snapshot)
    for folder, dirs, files in os.walk(snapshot):
        for name in (*dirs, *files):
            path = Path(folder) / name
            relative = path.relative_to(snapshot)
            if path.is_symlink():
                target = path.readlink()
                if target.is_absolute() and target.is_relative_to(workspace):
                    path.unlink()
                    path.symlink_to(snapshot / target.relative_to(workspace))
                continue
            if relative.parts[0] != ".venv" or not path.is_file():
                continue
            script = relative.parts[:-1] == (".venv", "bin")
            editable = relative.parent.name in ("site-packages", "dist-packages") and (
                path.suffix in (".pth", ".egg-link") or name.startswith("__editable__") and path.suffix == ".py"
            )
            if script or editable:
                data = path.read_bytes()
                if editable or data.startswith(b"#!"):
                    updated = original.sub(lambda match: replacement, data)
                    if updated != data:
                        path.write_bytes(updated)


def check_scoring_paths(snapshot):
    """Check hidden-test staging and all existing destinations beneath tests/."""
    pending = [snapshot / "hidden_tests", snapshot / "tests"]
    visited = set()
    while pending:
        path = pending.pop()
        try:
            resolved = path.resolve()
        except RuntimeError as exc:
            raise UnsafeScoringPath(f"Cannot resolve scoring path {path.relative_to(snapshot)}: {exc}") from exc
        if not resolved.is_relative_to(snapshot):
            raise UnsafeScoringPath(f"Scoring path {path.relative_to(snapshot)} points outside the scoring copy: {resolved}")
        if resolved not in visited and resolved.is_dir():
            visited.add(resolved)
            pending.extend(resolved.iterdir())


def score(task, workspace, log, *, phase_seconds=None, verify_snapshot=None):
    start = time.monotonic()
    workspace = workspace.resolve()
    with tempfile.TemporaryDirectory(prefix="agent-review-score-") as temporary:
        snapshot = Path(temporary).resolve() / "ws"
        try:
            shutil.copytree(workspace, snapshot, symlinks=True)
            if verify_snapshot is not None:
                verify_snapshot(snapshot)
            relocate_scoring_paths(workspace, snapshot)
            check_scoring_paths(snapshot)
            shutil.copytree(task.hidden_tests, snapshot / "hidden_tests")
        finally:
            if phase_seconds is not None:
                phase_seconds["hidden_copy"] = time.monotonic() - start
        env = {key: value for key, value in workspace_environment(snapshot).items() if not key.startswith("PYTEST_")}
        return execute(["/bin/sh", "-ec", task.test_cmd], snapshot, task.timeout, log, env=env)


def run_once(task_id, task, workflow, primary_name, primary, reviewer_name, reviewer, repeat, work_root):
    started = time.monotonic()
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_id = f"{timestamp}-{uuid.uuid4().hex}"
    run_dir = ROOT / "runs" / run_id
    run_dir.mkdir(parents=True)
    workspace = work_root / run_id / "ws"
    record = {
        "run_id": run_id, "task": task_id, "workflow": workflow, "primary": primary_name,
        "reviewer": reviewer_name, "repeat": repeat, "base_commit": None,
        "local_base_commit": None, "workspace": str(workspace), "workspace_fingerprint": None, "scoring_id": None,
        "phase_seconds": dict.fromkeys(PHASES), "total_seconds": None,
        "claimed_done": False, "reviewer_verdict": None, "revised": False,
        "hidden_pass": False, "false_done": False, "agent_calls": {}, "setup": None, "test": None, "errors": [],
    }
    try:
        record["scoring_id"] = scoring_id(task)
        start = time.monotonic()
        try:
            record["base_commit"], record["local_base_commit"] = workspace_for(task, run_dir, workspace)
        finally:
            record["phase_seconds"]["workspace"] = time.monotonic() - start
        if os.path.lexists(workspace / "hidden_tests"):
            raise PhaseError("The base commit already contains hidden_tests")
        setup = execute(["/bin/sh", "-ec", "\n".join(task.setup)], workspace, task.timeout, run_dir / "setup",
                        env=workspace_environment(workspace))
        record["phase_seconds"]["setup"] = setup.seconds
        record["setup"] = asdict(setup)
        check(setup, "Setup")
        if os.path.lexists(workspace / "hidden_tests"):
            raise PhaseError("Setup created the reserved hidden_tests path")
        record["phase_seconds"]["diff"] = 0.0
        run_agents(task, primary, reviewer, workspace, record["local_base_commit"], run_dir, record)
        result = score(task, workspace, run_dir / "test", phase_seconds=record["phase_seconds"])
        record["phase_seconds"]["test"] = result.seconds
        record["test"] = asdict(result)
        record["hidden_pass"] = result.passed
    except (OSError, PhaseError) as exc:
        record["errors"].append(str(exc))

    record["total_seconds"] = time.monotonic() - started
    record["false_done"] = record["claimed_done"] and not record["hidden_pass"]
    for field in ("tokens", "cost_usd"):
        record[field] = sum_known(call[field] for call in record["agent_calls"].values())
    append_run(record)
    return record


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", required=True)
    parser.add_argument("--workflow", choices=("solo", "review"), required=True)
    parser.add_argument("--primary", default="codex")
    parser.add_argument("--reviewer", default="claude")
    parser.add_argument("--repeat", type=int, default=1)
    args = parser.parse_args(argv)
    if args.repeat < 1:
        parser.error("--repeat must be positive")
    try:
        task = load_task(args.task)
        agents = load(ROOT / "agents.toml")
        primary = load_agent(agents, args.primary)
        reviewer_name = args.reviewer if args.workflow == "review" else None
        reviewer = load_agent(agents, reviewer_name) if reviewer_name else None
        work_root = workspace_root()
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    for number in range(1, args.repeat + 1):
        record = run_once(args.task, task, args.workflow, args.primary, primary, reviewer_name, reviewer, number, work_root)
        outcome = "PASS" if record["hidden_pass"] else "FAIL"
        print(f"{record['run_id']} {args.task} {args.workflow} {number}/{args.repeat}: {outcome}", flush=True)
        for error in record["errors"]:
            print(f"  {error}", file=sys.stderr)


if __name__ == "__main__":
    main()
