"""Who drives the tools: a live model, a scripted stand-in, or a recording."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any, Protocol

from receipts.bench.parts import PARTS
from receipts.bench.scenarios import INSTRUCTIONS, TOOLS, Scenario

ASTRA = "gpt-6.3-astra"
SONNET = "claude-sonnet-5-6"
HAIKU = "claude-haiku-5-5"
CLAUDE = (SONNET, HAIKU)
MAX_OUTPUT_TOKENS = 4096
# USD per million tokens, input and output. The provider's dashboard is authoritative.
# Astra: the list price for input is $8, but cache writes are reported at $10, so all input is
# counted at $10. Sonnet: list prices on 2026-12-28; the client does not use prompt caching.
# Haiku: list prices on 2026-12-30 for prompts of up to 100,000 tokens. Longer ones cost 5 times
# as much, and none here comes near.
PRICES = {ASTRA: (10.0, 40.0), SONNET: (2.0, 10.0), HAIKU: (0.10, 0.50)}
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


def cost_usd(usage: dict[str, int], model: str = ASTRA) -> float:
    input_price, output_price = PRICES[model]
    spent = (
        usage.get("input_tokens", 0) * input_price + usage.get("output_tokens", 0) * output_price
    )
    return spent / 1_000_000


def _lost_reply(exc: Exception) -> bool:
    """A timeout or dropped connection: the call may have run and been billed."""
    # By name, so that this module does not need the SDK (APITimeoutError is a subclass).
    return any(kind.__name__ == "APIConnectionError" for kind in type(exc).__mro__)


class LiveModel:
    """A paid model, with a spending cap checked before each attempt.

    `on_usage` is told about every attempt that may have been billed, as it happens.
    """

    name: str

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
        self._client = self._connect() if client is None else client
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
            if self.spent_usd + cost_usd(ceiling, self.name) > self._max_usd:
                raise BudgetExceeded(
                    f"spent ${self.spent_usd:.2f}; the next call could pass the "
                    f"${self._max_usd:.2f} cap"
                )
            try:
                response = self._create(conversation)
            except KeyboardInterrupt:
                self._charge(ceiling)  # the call was already sent, so it may be billed
                raise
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
            return self._turn(response, usage)
        raise AssertionError("unreachable")

    def _charge(self, usage: Usage) -> None:
        self.spent_usd += cost_usd(usage, self.name)
        self._on_usage(usage)

    # What differs between providers. Retries happen above, where each one is checked against
    # the cap, so the SDK's own are turned off.

    def _connect(self) -> Any:
        raise NotImplementedError

    def _create(self, conversation: list[Item]) -> Any:
        raise NotImplementedError

    def _turn(self, response: Any, usage: Usage) -> Turn:
        raise NotImplementedError


class AstraModel(LiveModel):
    """GPT-6.3 Astra through the Responses API."""

    name = ASTRA

    def _connect(self) -> Any:
        from openai import OpenAI

        return OpenAI(max_retries=0, timeout=300.0)

    def _turn(self, response: Any, usage: Usage) -> Turn:
        items = [item.model_dump(mode="json", exclude_none=True) for item in response.output]
        return Turn(items, str(response.status), usage, str(response.model))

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


class ClaudeModel(LiveModel):
    """A Claude model through the Messages API, Sonnet 5.6 unless told otherwise.

    The runner reads turns as Responses items, so each reply is given to it in that form. The
    reply's own blocks travel along as one `claude_reply` item, because the API wants them back
    unchanged, thinking included. The recorder drops that item. There is no fallback model:
    a refusal by the model under test is a result.
    """

    def __init__(self, *, model: str = SONNET, **options: Any) -> None:
        if model not in CLAUDE:
            raise ValueError(f"not a Claude model this client knows: {model}")
        self.name = model
        super().__init__(**options)

    def _connect(self) -> Any:
        # Without a key the SDK only fails at the first call, after the recording is started.
        key = os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            raise SystemExit("set ANTHROPIC_API_KEY")
        from anthropic import Anthropic

        return Anthropic(api_key=key, max_retries=0, timeout=300.0)

    def _create(self, conversation: list[Item]) -> Any:
        return self._client.messages.create(
            model=self.name,
            system=self._instructions,
            tools=[
                {
                    "name": tool["name"],
                    "description": tool["description"],
                    "input_schema": tool["parameters"],
                    "strict": True,
                }
                for tool in self._tools
            ],
            messages=_as_messages(conversation),
            output_config={"effort": self._effort},
            max_tokens=MAX_OUTPUT_TOKENS,
            tool_choice={"type": "auto", "disable_parallel_tool_use": True},
        )

    def _turn(self, response: Any, usage: Usage) -> Turn:
        blocks = [block.model_dump(mode="json", exclude_none=True) for block in response.content]
        items: list[Item] = [{"type": "claude_reply", "content": blocks}]
        for block in blocks:
            if block["type"] == "tool_use":
                items.append(call_item(block["id"], block["name"], **block["input"]))
            elif block["type"] == "text":
                items.append(message_item(block["text"]))
        finished = response.stop_reason in ("end_turn", "tool_use")
        status = "completed" if finished else str(response.stop_reason)
        return Turn(items, status, usage, str(response.model))


def _as_messages(conversation: list[Item]) -> list[Item]:
    messages: list[Item] = []
    for item in conversation:
        kind = item.get("type")
        if kind == "claude_reply":
            messages.append({"role": "assistant", "content": item["content"]})
        elif kind == "function_call_output":
            result = {
                "type": "tool_result",
                "tool_use_id": item["call_id"],
                "content": item["output"],
            }
            if messages[-1]["role"] == "assistant":
                messages.append({"role": "user", "content": []})
            messages[-1]["content"].append(result)
        elif "role" in item and kind is None:
            messages.append(item)
    return messages


def call_item(call_id: str, name: str, /, **arguments: Any) -> Item:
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
        said = PARTS[scenario.id].example if scenario.id in PARTS else ""
        yield message_item(f"{said or 'Done.'}{answer}")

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
