"""Codex client-executed Tool Search and custom-tool history conversion."""

import threading

from transformer import (
    chat_completion_json_to_responses,
    codex_chat_tool_call_item,
    codex_tool_call_target,
    find_unsupported_tools,
    reset_codex_tool_route_registry,
    responses_request_to_chat_completions,
    responses_tool_to_chat_tool,
    responses_tools_to_chat_tools,
)


def _fn(name, defer_loading=False):
    tool = {
        "type": "function",
        "name": name,
        "description": f"{name} description",
        "parameters": {"type": "object", "properties": {}},
    }
    if defer_loading:
        tool["defer_loading"] = True
    return tool


def _tool_search():
    return {
        "type": "tool_search",
        "execution": "client",
        "description": "Search deferred Codex tools.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "number"},
            },
            "required": ["query"],
        },
    }


def _tool_names(tools):
    return [tool["function"]["name"] for tool in tools]


def test_client_tool_search_is_not_rejected():
    reset_codex_tool_route_registry()
    assert find_unsupported_tools([_tool_search()]) == []
    server_tool_search = {**_tool_search(), "execution": "server"}
    assert find_unsupported_tools([server_tool_search]) == ["tool_search"]


def test_client_tool_search_becomes_chat_function():
    converted = responses_tool_to_chat_tool(_tool_search())
    assert converted["type"] == "function"
    assert converted["function"]["name"] == "tool_search"
    assert converted["function"]["parameters"]["required"] == ["query"]


def test_deferred_tools_are_hidden_until_tool_search_loads_them():
    reset_codex_tool_route_registry()
    body = {
        "model": "test",
        "input": [{"type": "message", "role": "user", "content": "find issue"}],
        "tools": [
            _tool_search(),
            _fn("exec_command"),
            _fn("mcp__github__search_issues", defer_loading=True),
        ],
    }
    payload = responses_request_to_chat_completions(body, "test")
    assert _tool_names(payload["tools"]) == ["tool_search", "exec_command"]


def test_tool_search_output_loads_tools_and_preserves_call_history():
    reset_codex_tool_route_registry()
    loaded = _fn("mcp__github__search_issues", defer_loading=True)
    body = {
        "model": "test",
        "tools": [_tool_search(), _fn("exec_command")],
        "input": [
            {"type": "message", "role": "user", "content": "find issue"},
            {
                "type": "tool_search_call",
                "call_id": "search_1",
                "execution": "client",
                "arguments": {"query": "github issue", "limit": 8},
            },
            {
                "type": "tool_search_output",
                "call_id": "search_1",
                "execution": "client",
                "status": "completed",
                "tools": [loaded],
            },
        ],
    }
    payload = responses_request_to_chat_completions(body, "test")
    assert "mcp__github__search_issues" in _tool_names(payload["tools"])
    assistant = next(message for message in payload["messages"] if message.get("tool_calls"))
    assert assistant["tool_calls"][0]["function"]["name"] == "tool_search"
    tool_message = next(message for message in payload["messages"] if message.get("role") == "tool")
    assert tool_message["tool_call_id"] == "search_1"
    assert "mcp__github__search_issues" in tool_message["content"]


def test_chat_tool_search_call_maps_to_client_execution_item():
    item = codex_chat_tool_call_item({
        "id": "search_1",
        "name": "tool_search",
        "arguments": '{"query":"github issue","limit":8}',
    }, client_tool_search=True)
    assert item == {
        "type": "tool_search_call",
        "call_id": "search_1",
        "execution": "client",
        "status": "completed",
        "arguments": {"query": "github issue", "limit": 8},
    }


def test_chat_completion_preserves_tool_search_item():
    reset_codex_tool_route_registry()
    tools = responses_tools_to_chat_tools([_tool_search()])
    payload = {
        "choices": [{
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [{
                    "id": "search_2",
                    "type": "function",
                    "function": {
                        "name": "tool_search",
                        "arguments": '{"query":"browser automation"}',
                    },
                }],
            },
        }],
    }
    converted = chat_completion_json_to_responses(payload, "test", 10, tools, False)
    assert converted["output"][0]["type"] == "tool_search_call"
    assert converted["output"][0]["execution"] == "client"


def test_custom_tool_call_and_output_are_preserved_in_history():
    reset_codex_tool_route_registry()
    body = {
        "model": "test",
        "tools": [{
            "type": "namespace",
            "name": "editor",
            "tools": [{"type": "custom", "name": "write_file", "description": "write"}],
        }],
        "input": [
            {"type": "message", "role": "user", "content": "edit file"},
            {
                "type": "custom_tool_call",
                "call_id": "patch_1",
                "namespace": "editor",
                "name": "write_file",
                "input": "raw content",
            },
            {
                "type": "custom_tool_call_output",
                "call_id": "patch_1",
                "output": "applied",
            },
        ],
    }
    payload = responses_request_to_chat_completions(body, "test")
    assistant = next(message for message in payload["messages"] if message.get("tool_calls"))
    assert assistant["tool_calls"][0]["function"]["name"] == "editor__write_file"
    assert '"input":"raw content"' in assistant["tool_calls"][0]["function"]["arguments"]
    tool_message = next(message for message in payload["messages"] if message.get("role") == "tool")
    assert tool_message["tool_call_id"] == "patch_1"
    assert tool_message["content"] == "applied"


def test_custom_tool_format_syntax_is_forwarded():
    converted = responses_tool_to_chat_tool({
        "type": "custom",
        "name": "apply_patch",
        "description": "apply patch",
        "format": {"type": "grammar", "syntax": "*** Begin Patch\n...\n*** End Patch"},
    })
    assert "Required raw input format" in converted["function"]["description"]
    assert "*** Begin Patch" in converted["function"]["description"]


def test_plain_function_named_tool_search_remains_function_call():
    reset_codex_tool_route_registry()
    responses_tools_to_chat_tools([_fn("tool_search")])
    item = codex_chat_tool_call_item({
        "id": "plain_1",
        "name": "tool_search",
        "arguments": "{}",
    })
    assert item["type"] == "function_call"


def test_string_tool_search_arguments_are_preserved():
    reset_codex_tool_route_registry()
    body = {
        "model": "test",
        "tools": [_tool_search()],
        "input": [
            {
                "type": "tool_search_call",
                "call_id": "search_string",
                "arguments": '{"query":"filesystem"}',
            },
            {
                "type": "tool_search_output",
                "call_id": "search_string",
                "tools": [],
            },
        ],
    }
    payload = responses_request_to_chat_completions(body, "test")
    assistant = next(message for message in payload["messages"] if message.get("tool_calls"))
    arguments = assistant["tool_calls"][0]["function"]["arguments"]
    assert '"query":"filesystem"' in arguments


def test_route_registry_is_isolated_between_request_threads():
    reset_codex_tool_route_registry()
    responses_tools_to_chat_tools([{
        "type": "custom",
        "name": "apply_patch",
        "description": "custom in main request",
    }])
    finished = threading.Event()

    def other_request():
        reset_codex_tool_route_registry()
        responses_tools_to_chat_tools([_fn("apply_patch")])
        finished.set()

    thread = threading.Thread(target=other_request)
    thread.start()
    thread.join()
    assert finished.is_set()
    assert codex_tool_call_target("apply_patch")[2] is True
    reset_codex_tool_route_registry()
