"""Thin, injectable wrapper over the Anthropic SDK that returns validated-by-caller JSON."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from .config import Settings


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


@dataclass(frozen=True)
class ProcResult:
    returncode: int
    stdout: str
    stderr: str = ""


# (argv, stdin text, timeout seconds[, env]) -> result; raises subprocess.TimeoutExpired / OSError.
# `env` (extra variables merged over os.environ) is only passed when there are overrides.
Runner = Callable[..., ProcResult]


def _run_subprocess(
    argv: list[str], stdin: str, timeout: float, env: dict[str, str] | None = None
) -> ProcResult:
    child_env = {**os.environ, **env} if env else None
    p = subprocess.run(
        argv, input=stdin, capture_output=True, text=True, timeout=timeout, env=child_env
    )
    return ProcResult(p.returncode, p.stdout, p.stderr)


CHAT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "answer": {"type": ["string", "null"]},
        "tool_calls": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"name": {"type": "string"}, "input": {"type": "object"}},
                "required": ["name", "input"],
            },
        },
    },
    "required": ["answer", "tool_calls"],
}


EXCERPT_CHARS = 200


def _excerpt(text: str | None, limit: int = EXCERPT_CHARS) -> str:
    """Short single-line excerpt of CLI output for error messages (never the prompt)."""
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit] + "…"


def _classify_failure(text: str) -> str:
    low = text.lower()
    if "not logged in" in low or "/login" in low or "authentication" in low:
        return "Claude Code is not logged in (run `claude` once and log in)"
    if "usage limit" in low or "rate limit" in low or "limit reached" in low:
        return "Claude usage limit reached"
    excerpt = _excerpt(text)
    return (
        f"Claude Code reported an error: {excerpt}" if excerpt else "Claude Code reported an error"
    )


_ENV_TOKEN = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)", re.DOTALL)


def _expand(value: str) -> str:
    return os.path.expandvars(os.path.expanduser(value))


def parse_claude_command(value: str) -> tuple[dict[str, str], list[str]]:
    """Split `[llm] claude_path` into (env overrides, command prefix); never uses a shell.

    Leading NAME=VALUE tokens are env overrides; `~` and `$VAR` are expanded in their values
    and in the program token. Raises ValueError (naming [llm] claude_path) if unusable.
    """
    try:
        tokens = shlex.split(value)
    except ValueError as exc:
        raise ValueError(f"invalid [llm] claude_path: {exc}") from None
    env: dict[str, str] = {}
    while tokens and (m := _ENV_TOKEN.fullmatch(tokens[0])):
        env[m.group(1)] = _expand(m.group(2))
        tokens.pop(0)
    if not tokens:
        raise ValueError("invalid [llm] claude_path: no command after the environment assignments")
    tokens[0] = _expand(tokens[0])
    return env, tokens


class ClaudeCodeLLM:
    """Runs the local `claude -p` CLI (the owner's Claude Code login); stateless per call."""

    def __init__(
        self, claude_path: str = "claude", runner: Runner | None = None, timeout: float = 180.0
    ) -> None:
        self._env, self._prefix = parse_claude_command(claude_path)
        self._run = runner or _run_subprocess
        self._timeout = timeout

    def _call(self, *, model: str, system: str, user: str, schema: dict[str, Any]) -> dict:
        argv = [
            *self._prefix,
            "-p",
            "--output-format",
            "json",
            "--json-schema",
            json.dumps(schema),
            "--model",
            model,
            "--system-prompt",
            system,
            "--tools",
            "",
            "--strict-mcp-config",
            "--setting-sources",
            "",
            "--no-session-persistence",
        ]
        try:
            if self._env:
                res = self._run(argv, user, self._timeout, self._env)
            else:
                res = self._run(argv, user, self._timeout)
        except subprocess.TimeoutExpired:
            raise LLMError(f"claude timed out after {self._timeout:.0f}s") from None
        except FileNotFoundError:
            raise LLMError(
                "claude CLI not found (install Claude Code or set [llm] claude_path)"
            ) from None
        except OSError as exc:
            raise LLMError(f"could not run claude: {type(exc).__name__}") from exc
        try:
            env = json.loads(res.stdout)
        except ValueError:
            env = None
        if not isinstance(env, dict):
            if res.returncode != 0:
                detail = _excerpt(res.stderr)
                suffix = f": {detail}" if detail else ""
                raise LLMError(f"claude exited with status {res.returncode}{suffix}")
            raise LLMError("claude returned unparsable output")
        if res.returncode != 0 or env.get("is_error"):
            detail = env.get("result") if isinstance(env.get("result"), str) else ""
            raise LLMError(_classify_failure(f"{detail} {res.stderr}"))
        out = env.get("structured_output")
        if out is None and isinstance(env.get("result"), str):
            try:
                out = json.loads(env["result"])
            except ValueError:
                out = None
        if not isinstance(out, dict):
            raise LLMError("claude returned no structured output")
        return out

    def complete_json(
        self, *, model: str, system: str, user: str, tool_name: str, schema: dict[str, Any]
    ) -> dict[str, Any]:
        return self._call(model=model, system=system, user=user, schema=schema)

    def chat(
        self,
        *,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> ChatTurn:
        names = {t["name"] for t in tools}
        out = self._call(
            model=model,
            system=_chat_system(system, tools),
            user=_render_transcript(messages),
            schema=CHAT_SCHEMA,
        )
        calls: list[ToolCall] = []
        for raw in out.get("tool_calls") or []:
            if not isinstance(raw, dict) or raw.get("name") not in names:
                raise LLMError("model requested an unknown tool")
            args = raw.get("input")
            calls.append(
                ToolCall(
                    f"toolu_{uuid.uuid4().hex[:16]}",
                    raw["name"],
                    args if isinstance(args, dict) else {},
                )
            )
        answer = out.get("answer")
        return ChatTurn(answer if isinstance(answer, str) else "", calls)


def _chat_system(system: str, tools: list[dict[str, Any]]) -> str:
    if not tools:
        rules = "No tools are available. Reply with the final answer in `answer`, tool_calls []."
        return f"{system}\n\n{rules}"
    specs = json.dumps(
        [
            {
                "name": t["name"],
                "description": t.get("description", ""),
                "input_schema": t.get("input_schema", {}),
            }
            for t in tools
        ],
        indent=2,
    )
    return (
        f"{system}\n\nThese tools are available ONLY through the `tool_calls` field of your "
        "JSON reply. You have no native tools: never call them directly (a direct call fails "
        'with "No such tool available"). To use one, list it in `tool_calls`; the results '
        f"come back in the next transcript.\n{specs}\n\n"
        "The conversation is given as a transcript. Reply with JSON: to use tools, put the calls "
        "in `tool_calls` (name and input matching the tool's input_schema) and answer null; once "
        "you have what you need, put the final reply in `answer` and tool_calls []."
    )


def _render_transcript(messages: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for m in messages:
        who = "User" if m.get("role") == "user" else "Assistant"
        content = m.get("content")
        if isinstance(content, str):
            parts.append(f"[{who}]\n{content}")
            continue
        for b in content or []:
            kind = b.get("type")
            if kind == "text":
                parts.append(f"[{who}]\n{b.get('text', '')}")
            elif kind == "tool_use":
                call = json.dumps({"name": b.get("name"), "input": b.get("input")})
                parts.append(f"[Assistant tool call {b.get('id')}]\n{call}")
            elif kind == "tool_result":
                parts.append(f"[Tool result {b.get('tool_use_id')}]\n{b.get('content', '')}")
    return "\n\n".join(parts)


def make_llm(
    settings: Settings,
    max_tokens: int = 1500,
    *,
    which: Callable[[str], str | None] | None = None,
    runner: Runner | None = None,
) -> LLM:
    """Pick the backend per `[llm] backend` (auto: API key, else `claude` on PATH)."""
    backend = settings.llm_backend
    key = settings.secrets.anthropic_api_key
    if backend == "api" or (backend == "auto" and key):
        return AnthropicLLM(key, max_tokens=max_tokens)
    path = settings.claude_path
    if not path:
        # Auto-detected: a single program, so quote it against shlex splitting.
        found = (which or shutil.which)("claude")
        path = shlex.quote(found) if found else None
    if backend == "claude-code" or path:
        try:
            return ClaudeCodeLLM(path or "claude", runner=runner)
        except ValueError as exc:
            raise LLMError(str(exc)) from None
    raise LLMError(
        "no Claude backend: set ANTHROPIC_API_KEY, or install Claude Code and log in "
        '(run `claude` once; see docs/guide.md "Claude access")'
    )
