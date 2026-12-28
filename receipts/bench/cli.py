"""What the commands of the benchmark and of the multi-step tasks share."""

from __future__ import annotations

import argparse
import json
import math
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from receipts.bench.models import ASTRA, cost_usd

# Assumed, not measured: average output per turn, most of it reasoning.
ASSUMED_OUTPUT_TOKENS = 500


def price(
    instructions: str,
    tools: list[dict[str, Any]],
    trials: Iterable[dict[str, Any]],
    reps: int,
    model: str = ASTRA,
) -> str:
    """Price these scripted conversations, at four characters per token."""
    fixed = len(json.dumps([instructions, tools]))
    tokens_in = turns = 0
    for trial in trials:
        history = 0
        for turn in trial["turns"]:
            tokens_in += (fixed + history + 400) // 4 + ASSUMED_OUTPUT_TOKENS * (history > 0)
            history += len(json.dumps(turn["items"])) + 300
            turns += 1
    usage = {"input_tokens": tokens_in, "output_tokens": turns * ASSUMED_OUTPUT_TOKENS}
    total = cost_usd({k: v * reps for k, v in usage.items()}, model)
    return (
        f"about {turns * reps} calls to {model}: "
        f"roughly ${total:.2f} (assumes {ASSUMED_OUTPUT_TOKENS} output tokens per call)"
    )


def replace_block(path: Path, name: str, text: str) -> None:
    start, end = f"<!-- {name}:start -->\n", f"<!-- {name}:end -->"
    before, rest = path.read_text(encoding="utf-8").split(start)
    path.write_text(before + start + text + end + rest.split(end)[1], encoding="utf-8")


def positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def dollars(value: str) -> float:
    amount = float(value)
    if not (math.isfinite(amount) and amount > 0):
        raise argparse.ArgumentTypeError("must be a positive amount")
    return amount
