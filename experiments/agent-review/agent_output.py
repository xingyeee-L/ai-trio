"""Extract a final response and reported usage from supported agent formats."""

import json
import math
from dataclasses import dataclass


@dataclass(frozen=True)
class AgentOutput:
    response: str = ""
    tokens: int | None = None
    cost_usd: float | None = None

    def last_line(self):
        return self.response.rstrip().split("\n")[-1].strip()


def sum_known(values):
    known = [value for value in values if value is not None]
    return sum(known) if known else None


def token_count(usage, fields):
    if not isinstance(usage, dict):
        return None
    return sum_known(usage[key] for key in fields if type(usage.get(key)) is int and usage[key] >= 0)


def parse_output(output, usage_format):
    if usage_format == "text":
        return AgentOutput(output)
    if usage_format == "claude_json":
        try:
            result = json.loads(output)
        except ValueError:
            return AgentOutput()
        if not isinstance(result, dict):
            return AgentOutput()
        response = result.get("result")
        tokens = token_count(result.get("usage"), (
            "input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens",
        ))
        cost = result.get("total_cost_usd")
        if type(cost) not in (int, float) or not math.isfinite(cost) or cost < 0:
            cost = None
        return AgentOutput(response if isinstance(response, str) else "", tokens, cost)

    response = ""
    turns = []
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "item.completed":
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                response = item["text"]
        if event.get("type") == "turn.completed":
            turns.append(token_count(event.get("usage"), ("input_tokens", "output_tokens")))
    return AgentOutput(response, sum_known(turns))
