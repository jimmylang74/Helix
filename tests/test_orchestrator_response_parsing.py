"""Tests for node LLM response parsing and the node JSON output contract."""

from HelixCore.orchestrator.orchestrator import parse_node_llm_response
from HelixCore.prompts.task_graph_prompts import (
    COMMON_JSON_CONTRACT,
    NODE_TOOLS_HEADING,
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


def test_json_contract_forbids_unescaped_quotes():
    assert "双引号必须写成" in COMMON_JSON_CONTRACT
    assert '\\"' in COMMON_JSON_CONTRACT


def test_node_tools_heading_matches_tools_field():
    assert '"tools"' in NODE_TOOLS_HEADING
    assert "tool_calls" not in NODE_TOOLS_HEADING
