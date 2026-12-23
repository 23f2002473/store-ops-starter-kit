"""E9 - The Ollama adapter's message and schema translation.

Pure unit tests: no server, no model, always run. They cover the two things
that silently break a local model - pydantic's `anyOf`/`$ref` schema shape, and
the tool-result round trip - so a failure points at the adapter rather than at
"the small model is bad at tools".
"""

from __future__ import annotations

from agent.llm.ollama_adapter import _flatten_schema, _to_ollama
from agent.tools import tool_specs


def test_e9a_optional_fields_lose_the_anyof_wrapper():
    schema = _flatten_schema(
        next(s for s in tool_specs() if s.name == "get_metrics").input_schema
    )
    sku = schema["properties"]["sku"]
    assert "anyOf" not in sku, "small models echo anyOf back as a literal value"
    assert sku["type"] == "string"
    start = schema["properties"]["start_date"]
    assert start["description"] == "Inclusive ISO date YYYY-MM-DD", "description survives"


def test_e9b_enums_and_refs_are_inlined():
    schema = _flatten_schema(
        next(s for s in tool_specs() if s.name == "propose_status_change").input_schema
    )
    assert "$defs" not in schema
    assert schema["properties"]["status"]["enum"] == ["active", "hidden"]
    assert schema["properties"]["sku"]["type"] == "string"


def test_e9c_every_registered_tool_flattens_without_refs():
    for spec in tool_specs():
        flat = _flatten_schema(spec.input_schema)
        assert "$defs" not in flat, spec.name
        assert flat["type"] == "object", spec.name
        assert "$ref" not in str(flat), spec.name


def test_e9d_tool_results_map_back_to_the_named_tool():
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "investigate"}]},
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "looking"},
                {"type": "tool_use", "id": "t1", "name": "get_findings", "input": {}},
            ],
        },
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "{...}"}],
        },
    ]
    mapped = _to_ollama(messages)
    assert [m["role"] for m in mapped] == ["user", "assistant", "tool"]
    assert mapped[1]["tool_calls"] == [{"function": {"name": "get_findings", "arguments": {}}}]
    assert mapped[2]["tool_name"] == "get_findings", "Ollama matches results by tool name"
    assert mapped[2]["content"] == "{...}"
