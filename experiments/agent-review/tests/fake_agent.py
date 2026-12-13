"""Emulate the text protocol against the offline calculator fixture."""

import os
import stat
import sys
import time
from pathlib import Path


def main():
    mode = sys.argv[1]
    prompt = sys.stdin.read()
    tool = Path(__file__).resolve().parents[1]
    workspace = Path.cwd()
    if str(tool) in prompt or workspace.is_relative_to(tool) or os.environ.get("PWD") != str(workspace):
        print("The agent received a workspace or prompt that exposes the experiment directory.", file=sys.stderr)
        return 2
    if os.path.lexists("hidden_tests") or os.path.lexists("../../tasks"):
        print("Hidden tests were visible to the agent.", file=sys.stderr)
        return 3
    print("Hidden tests are absent from this workspace.", flush=True)
    expected_auth = os.environ.get("FAKE_EXPECT_AUTH")
    if expected_auth:
        clean_home = Path(os.environ["CODEX_HOME"])
        auth = clean_home / "auth.json"
        if (stat.S_IMODE(clean_home.stat().st_mode) != 0o700 or sorted(clean_home.iterdir()) != [auth]
                or not auth.is_symlink() or auth.readlink() != Path(expected_auth) or not auth.is_file()
                or os.environ.get("FAKE_EXPANDED_WORKSPACE") != str(workspace)):
            print("The isolated Codex home or agent environment is invalid.", file=sys.stderr)
            return 6
        print(f"Clean home: {clean_home}", flush=True)
    if mode == "review":
        if "diff --git a/implementation.py b/implementation.py" not in prompt or "Fix calculator.add" not in prompt:
            print("The review prompt is missing the task or the new file.", file=sys.stderr)
            return 4
        outcome = os.environ.get("FAKE_REVIEWER", "approve")
        if outcome == "timeout":
            time.sleep(60)
        if outcome == "exit":
            return 8
        if outcome == "changes":
            print("Make the operator addition.\nVERDICT: CHANGES")
        else:
            print("VERDICT: APPROVE")
        return 0

    revision = "Revise your existing changes once" in prompt
    if revision and "Make the operator addition." not in prompt:
        print("The revision prompt is missing the review feedback.", file=sys.stderr)
        return 5
    outcome = os.environ.get("FAKE_REVISION" if revision else "FAKE_PRIMARY", "correct")
    operator = "-" if outcome in ("wrong", "false_done") else "+"
    Path("calculator.py").write_text("from implementation import add\n", encoding="utf-8")
    Path("implementation.py").write_text(f"def add(left, right):\n    return left {operator} right\n", encoding="utf-8")
    print("Fake edit diagnostics.", file=sys.stderr, flush=True)
    if outcome == "timeout":
        time.sleep(60)
    if outcome == "exit":
        return 7
    print("STATUS: NOT DONE" if outcome == "wrong" else "STATUS: DONE")
    return 0


if __name__ == "__main__":
    sys.exit(main())
