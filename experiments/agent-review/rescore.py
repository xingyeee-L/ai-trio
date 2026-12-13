#!/usr/bin/env python3
"""Score retained workspaces against the current task tests."""

import argparse
import sys
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from run import (ROOT, TASK_ID, PhaseError, UnsafeScoringPath, capture_diff, load_task, score, scoring_id,
                 without_git_index_lines)
from run_results import load_runs, update_scores


def verify_workspace(record, snapshot, run_dir, log_dir, timeout):
    base = record.get("local_base_commit")
    if not base:
        raise PhaseError("local base commit is missing")
    patch, fingerprint = capture_diff(snapshot, base, log_dir, "snapshot", timeout, fingerprint=True)
    previous = record.get("workspace_fingerprint")
    if previous is not None:
        if fingerprint != previous:
            raise PhaseError("workspace fingerprint changed")
    else:
        original = run_dir / "diff-final.diff"
        if not original.is_file():
            raise PhaseError("legacy record has no diff-final.diff for fingerprint verification")
        if without_git_index_lines(patch.read_bytes()) != without_git_index_lines(original.read_bytes()):
            raise PhaseError("workspace differs from saved diff-final.diff")
    return fingerprint


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_ids", metavar="RUN_ID", nargs="*")
    parser.add_argument("--all", action="store_true", help="rescore every retained workspace")
    args = parser.parse_args(argv)
    if args.all == bool(args.run_ids):
        parser.error("provide run IDs or --all")
    try:
        records = {record["run_id"]: record for record in load_runs()}
        selected = records if args.all else dict.fromkeys(args.run_ids)
        updates = {}
        for run_id in selected:
            record = records.get(run_id)
            if record is None or not TASK_ID.fullmatch(run_id):
                print(f"Skipping {run_id}: unknown run ID", file=sys.stderr)
                continue
            workspace = Path(record["workspace"]) if record.get("workspace") else None
            if workspace is None or not workspace.is_dir():
                print(f"Skipping {run_id}: retained workspace is missing", file=sys.stderr)
                continue
            try:
                task = load_task(record["task"])
                rescored_at = datetime.now(timezone.utc).isoformat(timespec="microseconds")
                run_dir = ROOT / "runs" / run_id
                log_dir = run_dir / "rescore" / rescored_at
                log_dir.mkdir(parents=True)
                update = {"rescored_at": rescored_at, "scoring_id": scoring_id(task)}

                def verify_snapshot(snapshot):
                    update["workspace_fingerprint"] = verify_workspace(record, snapshot, run_dir, log_dir, task.timeout)

                try:
                    result = score(task, workspace, log_dir / "test", verify_snapshot=verify_snapshot)
                except UnsafeScoringPath as exc:
                    print(f"{run_id}: {exc}", file=sys.stderr)
                    update["errors"] = [*record.get("errors", []), str(exc)]
                    result = None
            except (OSError, ValueError, PhaseError) as exc:
                print(f"Skipping {run_id}: {exc}", file=sys.stderr)
                continue
            passed = result is not None and result.passed
            updates[run_id] = update | {
                "hidden_pass": passed,
                "false_done": bool(record["claimed_done"] and not passed),
                "test": asdict(result) if result is not None else None,
            }
        if not updates:
            print("No runs rescored.")
            return 0
        update_scores(updates)
    except (OSError, ValueError, KeyError) as exc:
        print(f"Could not update scores: {exc}", file=sys.stderr)
        return 1
    for run_id, update in updates.items():
        outcome = "PASS" if update["hidden_pass"] else "FAIL"
        print(f"{run_id}: {outcome}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
