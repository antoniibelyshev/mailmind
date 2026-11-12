"""Thin, injectable wrapper over the Anthropic SDK that returns validated-by-caller JSON."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


class LLMError(RuntimeError):
    """The model call failed or returned no structured output."""


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    input: dict[str, Any]


@dataclass(frozen=True)
class ChatTurn:
    """One model reply: free text and/or tool calls (Anthropic-format messages in and out)."""

    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)


class LLM(Protocol):
    def complete_json(
        self, *, model: str, system: str, user: str, tool_name: str, schema: dict[str, Any]
    ) -> dict[str, Any]:
        """Return the JSON object the model produced for the given tool schema."""
        ...

    def chat(
        self,
        *,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> ChatTurn:
        """One turn of a tool-using conversation."""
        ...


class AnthropicLLM:
    """Forces a single tool call so the response is structured JSON."""

    def __init__(self, api_key: str | None, max_tokens: int = 1500) -> None:
        if not api_key:
            raise LLMError("ANTHROPIC_API_KEY is not set")
        import anthropic  # lazy: only needed for real calls

        self._client = anthropic.Anthropic(api_key=api_key)
        self._max_tokens = max_tokens

    def complete_json(
        self, *, model: str, system: str, user: str, tool_name: str, schema: dict[str, Any]
    ) -> dict[str, Any]:
        try:
            resp = self._client.messages.create(
                model=model,
                max_tokens=self._max_tokens,
                system=system,
                messages=[{"role": "user", "content": user}],
                tools=[
                    {"name": tool_name, "description": "Record the result.", "input_schema": schema}
                ],
                tool_choice={"type": "tool", "name": tool_name},
            )
        except Exception as exc:  # SDK/network errors; message only, never the prompt
            raise LLMError(f"Anthropic request failed: {type(exc).__name__}") from exc
        for block in resp.content:
            if getattr(block, "type", None) == "tool_use" and block.name == tool_name:
                if isinstance(block.input, dict):
                    return block.input
        raise LLMError("model returned no tool call")

    def chat(
        self,
        *,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> ChatTurn:
        try:
            resp = self._client.messages.create(
                model=model,
                max_tokens=self._max_tokens,
                system=system,
                messages=messages,
                tools=tools,
            )
        except Exception as exc:
            raise LLMError(f"Anthropic request failed: {type(exc).__name__}") from exc
        text: list[str] = []
        calls: list[ToolCall] = []
        for block in resp.content:
            kind = getattr(block, "type", None)
            if kind == "text":
                text.append(block.text)
            elif kind == "tool_use" and isinstance(block.input, dict):
                calls.append(ToolCall(block.id, block.name, block.input))
        return ChatTurn("".join(text), calls)
