"""Tests for current date/time injection into planning / node / finalizer prompts.

背景（真实故障）：2026-12-19 快速测试中，规划 LLM 因上下文无当前日期而凭空
猜测年份，构造搜索词"今日国内社会热点新闻 2024"，Exa 返回 2024 年 12 月旧闻；
节点执行与总结阶段既无日期基准也无时效核查规则，旧闻被当作"今日热点"交付。

本测试覆盖修复：
- build_datetime_section / build_planning_datetime_section：段构建与空值省略
- build_system_prompt_task_planning：{datetime_section} 占位符注入 + 相对时间
  基准规则；未提供日期时整段省略且无裸占位符泄漏
- get_node_system_prompt / get_finalizer_system_prompt：占位符注入、自定义
  提示词（无占位符）末尾追加、空值省略；Thinking 模板追加且不重复
- USER_PROMPT_FINALIZER：新闻时效核查要求（修复项 4）
- 编排器接线：三个阶段均从 state["context_injections"]["datetime"] 取日期；
  无注入时优雅降级（不崩溃、无日期段）
- Thinking 通道不冲突：其规划提示词走专用组装函数，不受 generic 注入影响
"""

from unittest.mock import MagicMock, patch

import pytest

from HelixCore.orchestrator.agent_state import create_initial_state
from HelixCore.orchestrator.config import AgentConfig
from HelixCore.orchestrator.orchestrator import AgentOrchestrator
from HelixCore.orchestrator.task_graph import TaskGraph
from HelixCore.prompts.task_graph_prompts import (
    PLANNING_RELATIVE_TIME_RULE,
    USER_PROMPT_FINALIZER,
    build_datetime_section,
    build_planning_datetime_section,
    build_system_prompt_task_planning,
    get_finalizer_system_prompt,
    get_node_system_prompt,
)
from HelixCore.prompts.thinking_prompts import (
    THINKING_INTENT_ID,
    build_thinking_planning_system_prompt,
)
import HelixCore.prompts.thinking_prompts  # noqa: F401  (导入即注册 thinking 节点/总结模板)

DT_TEXT = "日期时间: 2026-12-19 12:19:45\n星期: 星期六\n时区: UTC+8"


@pytest.fixture
def orchestrator():
    llm = MagicMock()
    llm.get_provider_model.return_value = ("unknown", "mock-model")
    return AgentOrchestrator(
        llm_backend=llm,
        config=AgentConfig(),
        event_sink=MagicMock(),
        intent_provider=MagicMock(),
        tool_registry=MagicMock(),
        event_bus=MagicMock(),
    )


# ── 日期段构建 ────────────────────────────────────────────────────


def test_build_datetime_section_with_text():
    section = build_datetime_section(DT_TEXT)
    assert section == f"## 当前日期时间\n{DT_TEXT}\n"


def test_build_datetime_section_empty_omits():
    assert build_datetime_section("") == ""
    assert build_datetime_section(None) == ""
    assert build_datetime_section("   ") == ""


def test_build_planning_datetime_section_adds_relative_time_rule():
    section = build_planning_datetime_section(DT_TEXT)
    assert "## 当前日期时间" in section
    assert DT_TEXT in section
    assert PLANNING_RELATIVE_TIME_RULE in section
    assert "禁止凭空猜测年份或月份" in PLANNING_RELATIVE_TIME_RULE


def test_build_planning_datetime_section_empty_omits():
    assert build_planning_datetime_section("") == ""


# ── 规划阶段 ──────────────────────────────────────────────────────


def test_planning_prompt_injects_datetime_and_rule():
    prompt = build_system_prompt_task_planning({}, tools=None, datetime_text=DT_TEXT)
    assert "## 当前日期时间" in prompt
    assert DT_TEXT in prompt
    assert "禁止凭空猜测年份或月份" in prompt
    assert "{datetime_section}" not in prompt


def test_planning_prompt_without_datetime_omits_section():
    prompt = build_system_prompt_task_planning({}, tools=None)
    assert "## 当前日期时间" not in prompt
    assert "{datetime_section}" not in prompt
    # 原模板其余部分不受影响
    assert "## 任务分解原则" in prompt


# ── 节点执行阶段 ──────────────────────────────────────────────────


def test_node_generic_prompt_injects_datetime_and_recency_rule():
    prompt = get_node_system_prompt("generic", tools=None, datetime_text=DT_TEXT)
    assert "## 当前日期时间" in prompt
    assert DT_TEXT in prompt
    assert "时效性核查（硬性）" in prompt
    assert "禁止将旧闻包装为当日新闻" in prompt
    assert "{datetime_section}" not in prompt


def test_node_generic_prompt_without_datetime_omits_section():
    prompt = get_node_system_prompt("generic", tools=None)
    assert "## 当前日期时间" not in prompt
    assert "{datetime_section}" not in prompt
    # 时效核查规则保留（其内部已含"未提供时"的降级口径）
    assert "时效性核查（硬性）" in prompt


def test_node_default_prompt_injects_datetime():
    prompt = get_node_system_prompt("unknown_intent", tools=None, datetime_text=DT_TEXT)
    assert "## 当前日期时间" in prompt
    assert "{datetime_section}" not in prompt


def test_custom_node_prompt_gets_datetime_appended():
    intents_cfg = {"myintent": {"node_prompt": "自定义节点提示词，无占位符。"}}
    prompt = get_node_system_prompt(
        "myintent", intents_cfg, tools=None, datetime_text=DT_TEXT
    )
    assert "自定义节点提示词，无占位符。" in prompt
    assert "## 当前日期时间" in prompt
    assert DT_TEXT in prompt
    assert "{datetime_section}" not in prompt


def test_thinking_node_prompt_gets_datetime_appended_once():
    # Thinking 节点模板本身无 {datetime_section} 占位符 → 末尾追加一次，
    # 不得出现重复的日期段标题
    prompt = get_node_system_prompt(THINKING_INTENT_ID, tools=None, datetime_text=DT_TEXT)
    assert "Thinking Node Execution Agent" in prompt
    assert prompt.count("## 当前日期时间") == 1
    assert "{datetime_section}" not in prompt


# ── 总结阶段 ──────────────────────────────────────────────────────


def test_finalizer_prompt_injects_datetime():
    prompt = get_finalizer_system_prompt("generic", datetime_text=DT_TEXT)
    assert "## 当前日期时间" in prompt
    assert DT_TEXT in prompt
    assert "{datetime_section}" not in prompt


def test_finalizer_prompt_without_datetime_omits_section():
    prompt = get_finalizer_system_prompt("generic")
    assert "## 当前日期时间" not in prompt
    assert "{datetime_section}" not in prompt


def test_custom_finalizer_prompt_gets_datetime_appended():
    intents_cfg = {"myintent": {"finalizer_prompt": "自定义总结提示词。"}}
    prompt = get_finalizer_system_prompt(
        "myintent", intents_cfg, datetime_text=DT_TEXT
    )
    assert "自定义总结提示词。" in prompt
    assert "## 当前日期时间" in prompt
    assert "{datetime_section}" not in prompt


def test_finalizer_user_prompt_requires_date_check():
    assert "新闻/资讯类汇总必须逐条保留完整日期（含年份）" in USER_PROMPT_FINALIZER
    assert "旧闻（日期）" in USER_PROMPT_FINALIZER
    assert "禁止将旧闻表述为当日新闻" in USER_PROMPT_FINALIZER


# ── Thinking 通道不冲突 ───────────────────────────────────────────


def test_thinking_planning_builder_unaffected_by_generic_injection():
    # Thinking 规划提示词走专用组装函数：日期段来自其自身 {datetime_section}
    # 占位符，与 generic 注入路径互不干扰，且不重复
    prompt = build_thinking_planning_system_prompt(datetime_text=DT_TEXT, tools=None)
    assert prompt.count("## 当前日期时间") == 1
    assert DT_TEXT in prompt
    # generic 规划专属的相对时间规则不会混入 Thinking 提示词
    assert PLANNING_RELATIVE_TIME_RULE not in prompt


# ── 编排器接线：三阶段从 context_injections 取日期 ────────────────


def _patch_budget(orch):
    patch.object(orch, "_check_token_budget", return_value=True).start()
    patch.object(orch, "_record_usage").start()


def test_planning_receives_datetime_from_injections(orchestrator):
    state = create_initial_state("查询今日热点新闻", "req_dt_plan")
    state["context_injections"] = {"datetime": DT_TEXT}
    _patch_budget(orchestrator)
    try:
        orchestrator.llm.ask_json.return_value = {
            "intent_type": "generic",
            "task_complete": True,
            "response": "ok",
        }
        orchestrator._task_planning(state)
    finally:
        patch.stopall()
    system_prompt = orchestrator.llm.ask_json.call_args.kwargs["system_prompt"]
    assert "## 当前日期时间" in system_prompt
    assert "禁止凭空猜测年份或月份" in system_prompt


def test_node_execution_receives_datetime_from_injections(orchestrator):
    state = create_initial_state("查询今日热点新闻", "req_dt_node")
    state["context_injections"] = {"datetime": DT_TEXT}
    state["intent_type"] = "generic"
    # 空 dict：让 get_node_system_prompt 走内置模板查找而非 MagicMock 配置
    orchestrator._intent_provider.get_registered_intents.return_value = {}
    graph = TaskGraph(nodes=[{"id": "node_1", "title": "搜索新闻", "depends": []}])
    orchestrator._graphs["req_dt_node"] = graph
    node = graph.get_node("node_1")
    _patch_budget(orchestrator)
    try:
        resp = MagicMock()
        resp.content = (
            '{"reason":"r","response":"done","node_complete":true,'
            '"tools":[],"need_update_node":false,"task_graph_nodes":[]}'
        )
        resp.tool_calls = None
        orchestrator.llm.ask_with_tools.return_value = resp
        orchestrator._execute_node(state, node, emit_stream=False)
    finally:
        patch.stopall()
    system_prompt = orchestrator.llm.ask_with_tools.call_args.kwargs["system_prompt"]
    assert "## 当前日期时间" in system_prompt
    assert "时效性核查（硬性）" in system_prompt


def test_finalizer_receives_datetime_from_injections(orchestrator):
    state = create_initial_state("查询今日热点新闻", "req_dt_fin")
    state["context_injections"] = {"datetime": DT_TEXT}
    state["intent_type"] = "generic"
    orchestrator._intent_provider.get_registered_intents.return_value = {}
    graph = TaskGraph(nodes=[{"id": "node_1", "title": "搜索新闻", "depends": []}])
    graph.set_node_done("node_1", "- 某新闻（2024年12月，来源）")
    orchestrator._graphs["req_dt_fin"] = graph
    _patch_budget(orchestrator)
    try:
        orchestrator.llm.ask_json.return_value = {
            "reason": "r",
            "final_answer": "a",
            "generated_files": [],
        }
        orchestrator._task_finalizer(state)
    finally:
        patch.stopall()
    system_prompt = orchestrator.llm.ask_json.call_args.kwargs["system_prompt"]
    assert "## 当前日期时间" in system_prompt
    assert DT_TEXT in system_prompt


def test_no_injections_graceful_degradation(orchestrator):
    # 未传 context_injections（如旧调用方/测试）：不崩溃，提示词无日期段、
    # 无裸占位符泄漏
    state = create_initial_state("查询今日热点新闻", "req_dt_none")
    _patch_budget(orchestrator)
    try:
        orchestrator.llm.ask_json.return_value = {
            "intent_type": "generic",
            "task_complete": True,
            "response": "ok",
        }
        orchestrator._task_planning(state)
    finally:
        patch.stopall()
    system_prompt = orchestrator.llm.ask_json.call_args.kwargs["system_prompt"]
    assert "## 当前日期时间" not in system_prompt
    assert "{datetime_section}" not in system_prompt
