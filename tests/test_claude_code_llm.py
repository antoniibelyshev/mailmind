import json
import subprocess
import sys
import types

import pytest

from mailmind.config import Secrets, Settings
from mailmind.llm import AnthropicLLM, ClaudeCodeLLM, LLMError, ProcResult, make_llm

TOOLS = [{"name": "search", "description": "find", "input_schema": {"type": "object"}}]


def envelope(**kw):
    return ProcResult(0, json.dumps({"type": "result", "is_error": False, **kw}))


class Fake:
    def __init__(self, result=None, exc=None):
        self.result, self.exc, self.calls = result, exc, []

    def __call__(self, argv, stdin, timeout, env=None):
        self.env = env
        self.calls.append((argv, stdin, timeout))
        if self.exc:
            raise self.exc
        return self.result


def llm(fake):
    return ClaudeCodeLLM("claude", runner=fake)


def test_complete_json_uses_schema_flags_and_stdin():
    fake = Fake(envelope(structured_output={"a": 1}))
    out = llm(fake).complete_json(
        model="m", system="sys", user="SECRET MAIL", tool_name="t", schema={"type": "object"}
    )
    assert out == {"a": 1}
    argv, stdin, _ = fake.calls[0]
    assert stdin == "SECRET MAIL" and not any("SECRET" in a for a in argv)
    assert argv[argv.index("--model") + 1] == "m"
    assert argv[argv.index("--tools") + 1] == ""
    assert argv[argv.index("--setting-sources") + 1] == ""
    assert "--strict-mcp-config" in argv and "--no-session-persistence" in argv
    assert json.loads(argv[argv.index("--json-schema") + 1]) == {"type": "object"}


def test_claude_path_command_env_and_args(monkeypatch):
    monkeypatch.setenv("HOME", "/home/o")
    fake = Fake(envelope(structured_output={"a": 1}))
    cmd = "CLAUDE_CONFIG_DIR=~/.claude-personal claude --foo"
    ClaudeCodeLLM(cmd, runner=fake).complete_json(
        model="m", system="s", user="u", tool_name="t", schema={}
    )
    assert fake.env == {"CLAUDE_CONFIG_DIR": "/home/o/.claude-personal"}
    argv = fake.calls[0][0]
    assert argv[:3] == ["claude", "--foo", "-p"]


def test_plain_claude_path_unchanged():
    fake = Fake(envelope(structured_output={"a": 1}))
    ClaudeCodeLLM("/x/claude", runner=fake).complete_json(
        model="m", system="s", user="u", tool_name="t", schema={}
    )
    assert fake.env is None and fake.calls[0][0][:2] == ["/x/claude", "-p"]


@pytest.mark.parametrize("bad", ["  ", "FOO=bar", 'claude "x'])
def test_invalid_claude_path_is_config_error(bad):
    with pytest.raises(LLMError, match=r"\[llm\] claude_path"):
        make_llm(settings("claude-code", path=bad), which=lambda n: None)


def test_auto_detected_path_with_spaces_is_one_program():
    fake = Fake(envelope(structured_output={"a": 1}))
    make_llm(settings(), which=lambda n: "/x/bin dir/claude", runner=fake).complete_json(
        model="m", system="s", user="u", tool_name="t", schema={}
    )
    assert fake.calls[0][0][0] == "/x/bin dir/claude"


def test_result_string_fallback():
    fake = Fake(envelope(result='{"a": 2}'))
    assert llm(fake).complete_json(model="m", system="s", user="u", tool_name="t", schema={}) == {
        "a": 2
    }


def test_chat_tool_call_turn_and_transcript():
    fake = Fake(
        envelope(
            structured_output={
                "answer": None,
                "tool_calls": [{"name": "search", "input": {"q": 1}}],
            }
        )
    )
    msgs = [
        {"role": "user", "content": "hi"},
        {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "x", "name": "search", "input": {}}],
        },
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "x", "content": "res"}],
        },
    ]
    turn = llm(fake).chat(model="m", system="sys", messages=msgs, tools=TOOLS)
    assert [(c.name, c.input) for c in turn.tool_calls] == [("search", {"q": 1})]
    assert turn.tool_calls[0].id and turn.text == ""
    argv, stdin, _ = fake.calls[0]
    assert "res" in stdin and "search" in stdin and "hi" in stdin
    assert "input_schema" in argv[argv.index("--system-prompt") + 1]


def test_chat_final_answer():
    fake = Fake(envelope(structured_output={"answer": "done", "tool_calls": []}))
    turn = llm(fake).chat(
        model="m", system="s", messages=[{"role": "user", "content": "q"}], tools=[]
    )
    assert turn.text == "done" and turn.tool_calls == []


def test_unknown_tool_rejected():
    fake = Fake(
        envelope(structured_output={"answer": None, "tool_calls": [{"name": "rm", "input": {}}]})
    )
    with pytest.raises(LLMError, match="unknown tool"):
        llm(fake).chat(model="m", system="s", messages=[], tools=TOOLS)


@pytest.mark.parametrize(
    "fake,match",
    [
        (Fake(exc=FileNotFoundError()), "not found"),
        (Fake(exc=subprocess.TimeoutExpired("claude", 1)), "timed out"),
        (Fake(ProcResult(1, "", "boom")), "status 1"),
        (Fake(ProcResult(0, "not json")), "unparsable"),
        (Fake(envelope(result="plain text")), "no structured output"),
        (
            Fake(envelope(is_error=True, result="Not logged in · Please run /login")),
            "not logged in",
        ),
        (Fake(envelope(is_error=True, result="Claude usage limit reached")), "usage limit"),
    ],
)
def test_errors_map_to_llmerror_without_prompt(fake, match):
    with pytest.raises(LLMError, match=match) as ei:
        llm(fake).complete_json(model="m", system="s", user="PRIVATE", tool_name="t", schema={})
    assert "PRIVATE" not in str(ei.value)


def settings(backend="auto", key=None, path=None):
    return Settings(llm_backend=backend, claude_path=path, secrets=Secrets(anthropic_api_key=key))


def test_auto_selection(monkeypatch):
    # a stub module: importing the real SDK made this the slowest test of a fresh environment
    sdk = types.SimpleNamespace(Anthropic=lambda **kw: object())
    monkeypatch.setitem(sys.modules, "anthropic", sdk)
    assert isinstance(make_llm(settings(key="k"), which=lambda n: "/bin/claude"), AnthropicLLM)
    assert isinstance(make_llm(settings(), which=lambda n: "/bin/claude"), ClaudeCodeLLM)
    with pytest.raises(LLMError, match="ANTHROPIC_API_KEY"):
        make_llm(settings(), which=lambda n: None)
    assert isinstance(
        make_llm(settings("claude-code", key="k"), which=lambda n: None), ClaudeCodeLLM
    )
    assert isinstance(
        make_llm(settings("api", key="k"), which=lambda n: "/bin/claude"), AnthropicLLM
    )
    with pytest.raises(LLMError):
        make_llm(settings("api"), which=lambda n: "/bin/claude")


def test_error_excerpts_are_truncated_and_actionable():
    long = "E" * 500
    with pytest.raises(LLMError) as e:
        llm(Fake(envelope(is_error=True, result=long))).complete_json(
            model="m", system="s", user="SECRET MAIL", tool_name="t", schema={}
        )
    msg = str(e.value)
    assert msg.startswith("Claude Code reported an error: EEE") and len(msg) < 260
    assert "SECRET" not in msg
    with pytest.raises(LLMError, match="status 2: bad model"):
        llm(Fake(ProcResult(2, "not json", "bad\nmodel"))).complete_json(
            model="m", system="s", user="u", tool_name="t", schema={}
        )


def test_chat_contract_tools_only_via_tool_calls_field():
    fake = Fake(envelope(structured_output={"answer": "ok", "tool_calls": []}))
    llm(fake).chat(model="m", system="sys", messages=[], tools=TOOLS)
    argv, _, _ = fake.calls[0]
    assert argv[argv.index("--tools") + 1] == ""
    system = argv[argv.index("--system-prompt") + 1]
    assert "ONLY through the `tool_calls` field" in system
    assert "never call them directly" in system
    assert '"name": "search"' in system
    schema = json.loads(argv[argv.index("--json-schema") + 1])
    assert {"answer", "tool_calls"} <= set(schema["properties"])
