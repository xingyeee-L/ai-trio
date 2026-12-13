#!/usr/bin/env python3
"""Summarize the experiment's JSONL results as Markdown."""

import argparse
import statistics
import sys
from collections import defaultdict
from decimal import Decimal

from agent_output import sum_known
from run_results import load_runs


METRICS = "Runs | Hidden pass | False done | Review changes | Median seconds | Tokens | Cost (USD)"


def rate(numerator, denominator):
    return f"{numerator / denominator:.1%}" if denominator else "N/A"


def metrics(records):
    count = len(records)
    verdicts = [row["reviewer_verdict"] for row in records if row["reviewer_verdict"] in ("CHANGES", "APPROVE")]
    tokens = sum_known(row["tokens"] for row in records)
    cost = sum_known(Decimal(str(row["cost_usd"])) for row in records if row["cost_usd"] is not None)
    return [
        str(count),
        rate(sum(row["hidden_pass"] for row in records), count),
        rate(sum(row["false_done"] for row in records), count),
        rate(verdicts.count("CHANGES"), len(verdicts)),
        f"{statistics.median(row['total_seconds'] for row in records):.2f}",
        str(tokens) if tokens is not None else "N/A",
        f"{cost:f}" if cost is not None else "N/A",
    ]


def render(records):
    by_task = defaultdict(list)
    by_workflow = defaultdict(list)
    for row in records:
        group_key = (row["workflow"], row["primary"], row["reviewer"] or "", row.get("scoring_id") or "legacy")
        by_task[(row["task"], *group_key)].append(row)
        by_workflow[group_key].append(row)
    columns = "Workflow | Primary | Reviewer | Scoring ID"
    metrics_alignment = " | ".join(["---:"] * 7) + " |"
    lines = [
        "## By task, workflow, agents, and scoring ID",
        "",
        f"| Task | {columns} | {METRICS} |",
        f"| --- | --- | --- | --- | --- | {metrics_alignment}",
    ]
    for (task, workflow, primary, reviewer, scoring), group in sorted(by_task.items()):
        lines.append("| " + " | ".join([task, workflow, primary, reviewer or "N/A", scoring, *metrics(group)]) + " |")
    lines.extend([
        "", "## By workflow, agents, and scoring ID", "", f"| {columns} | {METRICS} |",
        f"| --- | --- | --- | --- | {metrics_alignment}",
    ])
    for (workflow, primary, reviewer, scoring), group in sorted(by_workflow.items()):
        lines.append("| " + " | ".join([workflow, primary, reviewer or "N/A", scoring, *metrics(group)]) + " |")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args(argv)
    try:
        print(render(load_runs()))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"Could not summarize results: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
