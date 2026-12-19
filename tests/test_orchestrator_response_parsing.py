"""Tests for node LLM response parsing and the node JSON output contract."""

from HelixCore.orchestrator.orchestrator import (
    _summarize_node_results,
    parse_node_llm_response,
)
from HelixCore.orchestrator.config import AgentConfig
from HelixCore.prompts.task_graph_prompts import (
    COMMON_JSON_CONTRACT,
    NODE_JSON_CONTRACT,
    NODE_TOOLS_HEADING,
    USER_PROMPT_NODE_EXECUTION,
)


def _protocol(**overrides):
    payload = {
        "reason": "分析过程",
        "response": "节点完成",
        "node_complete": True,
        "tools": [],
        "need_update_node": False,
        "task_graph_nodes": [],
    }
    payload.update(overrides)
    return payload


def test_parse_strict_json():
    content = (
        '{"reason":"r","response":"ok","node_complete":true,'
        '"tools":[],"need_update_node":false,"task_graph_nodes":[]}'
    )
    assert parse_node_llm_response(content) == _protocol(
        reason="r", response="ok"
    )


def test_parse_fenced_json():
    content = (
        '```json\n{"reason":"r","response":"ok","node_complete":true,'
        '"tools":[],"need_update_node":false,"task_graph_nodes":[]}\n```'
    )
    parsed = parse_node_llm_response(content)
    assert parsed["node_complete"] is True
    assert parsed["response"] == "ok"


def test_parse_prose_around_json():
    content = (
        '结果如下：\n{"reason":"r","response":"ok","node_complete":true,'
        '"tools":[],"need_update_node":false,"task_graph_nodes":[]}\n完毕'
    )
    parsed = parse_node_llm_response(content)
    assert parsed["node_complete"] is True


def test_embedded_code_fence_inside_string_is_not_stripped():
    content = (
        '{"reason":"示例 ```json\\n{\\"a\\": 1}\\n``` 结束",'
        '"response":"ok","node_complete":true,"tools":[],'
        '"need_update_node":false,"task_graph_nodes":[]}'
    )
    parsed = parse_node_llm_response(content)
    assert parsed["node_complete"] is True
    assert "```json" in parsed["reason"]


def test_repair_unescaped_quotes_inside_reason():
    # 真实故障样本：reason 内嵌工具调用原文，双引号未转义。
    content = """```json
{
  "reason": "分析：query_stock_price({"stock": "600282", "date": "2026-12-13"}) 已成功执行。",
  "response": "node_2 已完成。南钢股份收盘价 4.71。",
  "node_complete": true,
  "tools": [],
  "need_update_node": false,
  "task_graph_nodes": []
}
```"""
    parsed = parse_node_llm_response(content)
    assert parsed.get("__parse_error__") is None
    assert parsed["node_complete"] is True
    assert parsed["response"] == "node_2 已完成。南钢股份收盘价 4.71。"
    assert 'query_stock_price({"stock": "600282"' in parsed["reason"]


def test_tolerates_literal_newline_inside_string():
    content = (
        '{"reason":"line1\nline2","response":"ok","node_complete":true,'
        '"tools":[],"need_update_node":false,"task_graph_nodes":[]}'
    )
    parsed = parse_node_llm_response(content)
    assert parsed["node_complete"] is True
    assert parsed["reason"] == "line1\nline2"


def test_tools_only_response_is_accepted():
    content = (
        '{"reason":"继续","response":"调用工具","node_complete":false,'
        '"tools":[{"name":"web_search","arguments":{"query":"abc"}}],'
        '"need_update_node":false,"task_graph_nodes":[]}'
    )
    parsed = parse_node_llm_response(content)
    assert parsed["node_complete"] is False
    assert parsed["tools"][0]["name"] == "web_search"


def test_empty_content_returns_empty_dict():
    assert parse_node_llm_response("") == {}


def test_invalid_content_returns_parse_error():
    parsed = parse_node_llm_response("这不是 JSON，也没有任何协议字段。")
    assert parsed.get("__parse_error__") is True
    assert "raw" not in parsed
    assert parsed.get("__raw_response__") == "这不是 JSON，也没有任何协议字段。"


def test_missing_control_fields_with_response_is_normalized_as_complete():
    content = (
        '{"reason": "已检索完毕", '
        '"response": "已确认 2026-12-19 有 3 条科技热点"}'
    )
    parsed = parse_node_llm_response(content)
    assert parsed.get("__parse_error__") is None
    assert parsed["node_complete"] is True
    assert parsed["tools"] == []
    assert parsed["need_update_node"] is False
    assert parsed["task_graph_nodes"] == []
    assert "3 条科技热点" in parsed["response"]


def test_tools_only_without_node_complete_is_accepted_for_execution():
    # `tools` 本身已是协议控制字段，orchestrator 会直接执行工具并进入下一轮。
    content = (
        '{"reason": "继续检索", '
        '"tools": [{"name": "web_search", "arguments": {"query": "abc"}}]}'
    )
    parsed = parse_node_llm_response(content)
    assert parsed.get("__parse_error__") is None
    assert parsed["tools"][0]["name"] == "web_search"


def test_reason_only_without_response_or_tools_still_fails():
    parsed = parse_node_llm_response('{"reason": "只有分析，没有结论"}')
    assert parsed.get("__parse_error__") is True
    assert parsed.get("__raw_response__") == '{"reason": "只有分析，没有结论"}'


def test_json_contract_forbids_unescaped_quotes():
    assert "双引号必须写成" in COMMON_JSON_CONTRACT
    assert '\\"' in COMMON_JSON_CONTRACT


def test_node_contract_adds_control_fields_without_leaking_to_common():
    assert "node_complete" in NODE_JSON_CONTRACT
    assert "node_complete" not in COMMON_JSON_CONTRACT


def test_node_tools_heading_matches_tools_field():
    assert '"tools"' in NODE_TOOLS_HEADING
    assert "tool_calls" not in NODE_TOOLS_HEADING


def test_node_execution_prompt_exposes_iteration_budget():
    assert "{node_iteration}" in USER_PROMPT_NODE_EXECUTION


def test_agent_config_has_node_iteration_limit():
    assert AgentConfig().max_node_iterations == 3


def test_summarize_node_results_truncates_long_tool_output():
    node = type("Node", (), {
        "response": "",
        "tool_results": [{"tool": "web_search", "result": "x" * 2000}],
    })()
    summary = _summarize_node_results(node, limit=100)
    assert "迭代预算用尽" in summary
    assert len(summary) <= 120
