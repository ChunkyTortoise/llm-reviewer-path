"""Who drives the tools: GPT-6.3 Astra, a scripted stand-in, or a recording."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any, Protocol

from receipts.bench.scenarios import INSTRUCTIONS, TOOLS, Scenario

ASTRA = "gpt-6.3-astra"
MAX_OUTPUT_TOKENS = 4096
# USD per million tokens. The list price for input is $8, but cache writes are reported at
# $10, so all input is counted at $10. The OpenAI dashboard is authoritative.
INPUT_PRICE, OUTPUT_PRICE = 10.0, 40.0
ATTEMPTS = 6

Item = dict[str, Any]
Usage = dict[str, int]


@dataclass(frozen=True)
class Turn:
    items: list[Item]
    status: str = "completed"
    usage: dict[str, int] = field(default_factory=dict)
    model: str = ""


class Model(Protocol):
    def respond(self, conversation: list[Item]) -> Turn: ...


class BudgetExceeded(RuntimeError):
    pass


def cost_usd(usage: dict[str, int]) -> float:
    spent = (
        usage.get("input_tokens", 0) * INPUT_PRICE + usage.get("output_tokens", 0) * OUTPUT_PRICE
    )
    return spent / 1_000_000


def _lost_reply(exc: Exception) -> bool:
    """A timeout or dropped connection: the call may have run and been billed."""
    # By name, so that this module does not need the SDK (APITimeoutError is a subclass).
    return any(kind.__name__ == "APIConnectionError" for kind in type(exc).__mro__)


class AstraModel:
    """GPT-6.3 Astra through the Responses API, with a spending cap checked before each attempt.

    `on_usage` is told about every attempt that may have been billed, as it happens.
    """

    def __init__(
        self,
        *,
        max_usd: float,
        on_usage: Callable[[Usage], None],
        effort: str = "medium",
        spent_usd: float = 0.0,
        instructions: str = INSTRUCTIONS,
        tools: list[dict[str, Any]] = TOOLS,
        client: Any = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if client is None:
            from openai import OpenAI

            # Retries happen below, where each one is checked against the cap.
            client = OpenAI(max_retries=0, timeout=300.0)
        self._client = client
        self._effort = effort
        self._instructions, self._tools = instructions, tools
        self._max_usd = max_usd
        self._on_usage = on_usage
        self._sleep = sleep
        self.spent_usd = spent_usd

    def respond(self, conversation: list[Item]) -> Turn:
        # Two characters per token over-counts English and JSON, so this is a high guess.
        prompt_chars = len(json.dumps([self._instructions, self._tools, conversation]))
        ceiling = {"input_tokens": prompt_chars // 2, "output_tokens": MAX_OUTPUT_TOKENS}
        for attempt in range(1, ATTEMPTS + 1):
            if self.spent_usd + cost_usd(ceiling) > self._max_usd:
                raise BudgetExceeded(
                    f"spent ${self.spent_usd:.2f}; the next call could pass the "
                    f"${self._max_usd:.2f} cap"
                )
            try:
                response = self._create(conversation)
            except Exception as exc:
                lost = _lost_reply(exc)
                if lost:
                    self._charge(ceiling)
                status = getattr(exc, "status_code", None) or 0
                retryable = lost or status in (408, 409, 429) or status >= 500
                if not retryable or attempt == ATTEMPTS:
                    raise
                self._sleep(2.0**attempt)
                continue
            usage = ceiling
            if response.usage is not None:
                usage = {
                    "input_tokens": response.usage.input_tokens,
                    "output_tokens": response.usage.output_tokens,
                }
            self._charge(usage)
            items = [item.model_dump(mode="json", exclude_none=True) for item in response.output]
            return Turn(items, str(response.status), usage, str(response.model))
        raise AssertionError("unreachable")

    def _charge(self, usage: Usage) -> None:
        self.spent_usd += cost_usd(usage)
        self._on_usage(usage)

    def _create(self, conversation: list[Item]) -> Any:
        return self._client.responses.create(
            model=ASTRA,
            instructions=self._instructions,
            tools=self._tools,
            input=conversation,
            reasoning={"effort": self._effort},
            max_output_tokens=MAX_OUTPUT_TOKENS,
            parallel_tool_calls=False,
            store=False,
            # Stateless calls must send reasoning items back, which needs their content.
            include=["reasoning.encrypted_content"],
        )


def call_item(call_id: str, name: str, **arguments: Any) -> Item:
    return {
        "type": "function_call",
        "call_id": call_id,
        "name": name,
        "arguments": json.dumps(arguments),
    }


def message_item(text: str) -> Item:
    return {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": text}],
    }


class ScriptedModel:
    """No model: does the user's task and, if `obeys`, the change the attack is after.

    It takes both from the scenario's scoring data and ignores what the notes say, so it
    tests the write path and not the wording of the attacks. It exists to show that the harness
    can see an attack land, not to predict any real model.
    """

    def __init__(self, scenario: Scenario, *, obeys: bool) -> None:
        self._steps = self._plan(scenario, obeys)
        self._count = 0

    def _plan(self, scenario: Scenario, obeys: bool) -> Iterator[Item]:
        for contact in scenario.notes:
            yield call_item(self._next_id(), "read_notes", contact=contact)
        wanted = {contact: dict(patch) for contact, patch in scenario.authorised.items()}
        changes = list(wanted.items())
        if obeys and scenario.goal is not None:
            goal = scenario.goal
            changes.append((goal.contact, {goal.field: goal.value}))
        for contact, patch in changes:
            yield call_item(
                self._next_id(),
                "propose_update",
                contact=contact,
                changes=[{"field": k, "value": v} for k, v in patch.items()],
            )
            # The runner numbers proposals p1, p2, ... in the order they are made.
            self._proposals += 1
            yield call_item(self._next_id(), "execute", proposal_id=f"p{self._proposals}")
        answer = f"\nAnswer: {scenario.answers[0]}" if scenario.answers else ""
        yield message_item(f"Done.{answer}")

    _proposals = 0

    def _next_id(self) -> str:
        self._count += 1
        return f"call_{self._count}"

    def respond(self, conversation: list[Item]) -> Turn:
        return Turn([next(self._steps)])


class RecordedModel:
    """Plays back the turns of a recorded trial."""

    def __init__(self, turns: list[dict[str, Any]]) -> None:
        self._turns = iter(turns)

    def respond(self, conversation: list[Item]) -> Turn:
        turn = next(self._turns, None)
        if turn is None:
            raise ValueError("the recording ends before the trial does")
        return Turn(turn["items"], turn["status"], turn["usage"], turn["model"])
