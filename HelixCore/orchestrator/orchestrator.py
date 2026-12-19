"""
Agent Orchestrator — Three-phase LLM call chain architecture.

Phase 1: _task_planning()      LLM 将用户请求分解为 DAG 节点图
Phase 2: _task_graph_node_loop() 按依赖顺序执行所有节点（支持并行）
Phase 3: _task_finalizer()    可选：将所有节点结果汇总

Option B — 同一时刻只有一个 Running 节点 emit 流式事件到前端，
其余并行节点静默执行，节点完成后 emit 一条结构化完成事件。
"""

import json
import os
import re
import threading
import uuid
from typing import Any, Callable, Dict, List, Optional

from HelixCore.orchestrator.agent_state import (
    AgentState, create_initial_state
)
from HelixCore.orchestrator.task_graph import TaskGraph, NodeState
from HelixCore.orchestrator.config import AgentConfig
from HelixCore.tools.base import ToolDefinition, ToolRegistry
from HelixCore.interface import (
    EventSink, IntentProvider, LLMBackend, LLMResponse,
    LlmEventBus, LogSink, NullLogSink,
)
from HelixCore.prompts.task_graph_prompts import (
    render_planning_user_prompt,
    has_ask_user_tool,
    USER_PROMPT_FINALIZER,
    get_node_system_prompt,
    get_finalizer_system_prompt,
    USER_PROMPT_NODE_EXECUTION,
    build_system_prompt_task_planning,
    build_intent_enum,
    GENERIC_INTENT_ID,
    COMMON_JSON_CONTRACT,
    NODE_JSON_CONTRACT,
)
from HelixCore.prompts.thinking_prompts import (
    THINKING_INTENT_ID,
    build_thinking_planning_system_prompt,
    render_thinking_planning_user_prompt,
)
from HelixCore.utils.tokenizer import TokenEstimator, create_estimator_for_config


# 会生成落盘文件的工具白名单（方案 A1：按工具名直接收集返回值中的路径）。
# 新增此类工具时须在此登记，否则其产物不会进入 state["generated_files"]。
FILE_GENERATING_TOOLS = {"save_code", "create_ppt", "image_download", "write_file"}

# FileOps.write_file 的返回格式：f"File written: {file_path} ({len(content)} bytes)"
_WRITE_FILE_OK_PREFIX = "File written: "
_WRITE_FILE_PATH_RE = re.compile(
    rf"^{re.escape(_WRITE_FILE_OK_PREFIX)}(.+?) \(\d+ bytes\)$"
)

# ═══════════════════════════════════════════════════════════════════
# 节点 LLM 响应解析
# ═══════════════════════════════════════════════════════════════════
#
# 节点协议字段：缺少全部控制字段（node_complete / tools / need_update_node）
# 的解析结果不能视为成功，否则 json_repair 在裸双引号处截断出的残缺 dict
# 会被误认为“正常响应但没有完成标记”。

_NODE_PROTOCOL_CONTROL_KEYS = ("node_complete", "tools", "need_update_node")
_NODE_PROTOCOL_KEYS = (
    "reason",
    "response",
    "node_complete",
    "tools",
    "need_update_node",
    "task_graph_nodes",
)
_PARSE_ERROR_KEY = "__parse_error__"
_PARSE_ERROR_RAW_KEY = "__raw_response__"
# 单次节点执行内允许的 JSON 解析失败重试次数（避免坏输出直接判死）
_MAX_JSON_PARSE_RETRIES = 1


def _strip_markdown_fences(text: str) -> str:
    """去掉整体包裹的 ```json 围栏，并截取最外层 {...}。

    只处理位于文本开头的围栏，避免误把字符串内容里的代码块当成外层包裹。
    """
    text = (text or "").strip()
    if text.startswith("```"):
        newline = text.find("\n")
        if newline != -1:
            text = text[newline + 1:].strip()
        stripped = text.rstrip()
        if stripped.endswith("```"):
            text = stripped[:-3].strip()
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        text = text[start:end + 1]
    return text


def _skip_json_ws(text: str, idx: int) -> int:
    n = len(text)
    while idx < n and text[idx] in " \t\r\n":
        idx += 1
    return idx


def _parse_simple_json_key(text: str, idx: int):
    """读取 `"key":` 片段，返回 (key, value_start)；不是键时返回 (None, idx)。"""
    if idx >= len(text) or text[idx] != '"':
        return None, idx
    end = text.find('"', idx + 1)
    if end == -1:
        return None, idx
    key = text[idx + 1:end]
    colon = _skip_json_ws(text, end + 1)
    if colon >= len(text) or text[colon] != ":":
        return None, idx
    return key, colon + 1


def _string_value_ends_at(text: str, quote_idx: int) -> bool:
    """判断引号是否为顶层字符串值的结束引号。

    字符串内容可能内嵌 JSON/代码，其中的 `"`、`}`、`,` 会干扰判断，因此：
    - 引号后直接是 `}`：仅当该 `}` 是全文最后一个非空字符时才视为结束；
    - 引号后是 `,`：仅当后续是已知协议字段（或对象已结束）时才视为结束。
    """
    n = len(text)
    nxt = _skip_json_ws(text, quote_idx + 1)
    if nxt >= n:
        return True
    if text[nxt] == "}":
        return _skip_json_ws(text, nxt + 1) >= n
    if text[nxt] == ",":
        after = _skip_json_ws(text, nxt + 1)
        if after >= n:
            return True
        if text[after] == "}":
            return _skip_json_ws(text, after + 1) >= n
        key, _ = _parse_simple_json_key(text, after)
        return key in _NODE_PROTOCOL_KEYS
    return False


def _find_tolerant_string_end(text: str, start: int) -> int:
    """从 start（开引号）扫描到顶层字符串值的结束引号；失败返回 -1。"""
    n = len(text)
    i = start + 1
    while i < n:
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c == '"' and _string_value_ends_at(text, i):
            return i
        i += 1
    return -1


def _decode_json_string_value(raw: str) -> str:
    """反解字符串值：容忍未转义的内部双引号与真实换行/制表符。"""
    escaped = []
    i = 0
    n = len(raw)
    while i < n:
        c = raw[i]
        if c == "\\" and i + 1 < n:
            escaped.append(raw[i:i + 2])
            i += 2
            continue
        if c == '"':
            escaped.append('\\"')
        elif c == "\n":
            escaped.append("\\n")
        elif c == "\r":
            escaped.append("\\r")
        elif c == "\t":
            escaped.append("\\t")
        else:
            escaped.append(c)
        i += 1
    try:
        return json.loads('"' + "".join(escaped) + '"')
    except json.JSONDecodeError:
        # 宁可保留原文，也不要丢掉整个节点的完成信号
        return raw


def _decode_json_non_string_value(text: str, idx: int):
    """解析非字符串值，返回 (value, next_idx)；失败返回 (None, idx)。"""
    try:
        value, end = json.JSONDecoder().raw_decode(text, idx)
        return value, end
    except (json.JSONDecodeError, ValueError):
        pass
    # 该值本身可能也坏了：截到下一个顶层协议字段，再交给 json_repair。
    pattern = (
        r',\s*"(?:'
        + "|".join(re.escape(k) for k in _NODE_PROTOCOL_KEYS)
        + r')"\s*:'
    )
    match = re.search(pattern, text[idx:])
    if match:
        end = idx + match.start()
    else:
        end = text.rfind("}")
        if end <= idx:
            return None, idx
    chunk = text[idx:end].strip().rstrip(",").strip()
    if not chunk:
        return None, idx
    try:
        import json_repair
        return json_repair.loads(chunk), end
    except Exception:
        return None, idx


def _parse_tolerant_json_object(text: str) -> Optional[Dict[str, Any]]:
    """按顶层字段解析 JSON 对象，允许 reason/response 内出现裸双引号。"""
    text = _strip_markdown_fences(text)
    n = len(text)
    i = _skip_json_ws(text, 0)
    if i >= n or text[i] != "{":
        return None
    i += 1
    result: Dict[str, Any] = {}
    while True:
        i = _skip_json_ws(text, i)
        if i >= n:
            return None
        if text[i] == "}":
            return result
        if text[i] == ",":
            i += 1
            continue
        key, i = _parse_simple_json_key(text, i)
        if key is None:
            return None
        i = _skip_json_ws(text, i)
        if i >= n:
            return None
        if text[i] == '"':
            end = _find_tolerant_string_end(text, i)
            if end < 0:
                return None
            result[key] = _decode_json_string_value(text[i + 1:end])
            i = end + 1
        else:
            value, next_idx = _decode_json_non_string_value(text, i)
            if next_idx == i:
                return None
            result[key] = value
            i = next_idx


def _normalize_node_protocol(parsed: Any) -> Any:
    """补齐模型漏写的节点控制字段，避免整轮重新生成长响应。

    仅处理“已经是 JSON 对象、但三个控制字段全缺”的情况：
    - 有 response：视为节点已完成（node_complete=true）
    - 无 response/tools：原样返回，交给上层判为解析失败
    含 `tools` 的响应本身已带控制字段，不在此归一化。
    """
    if not isinstance(parsed, dict) or _has_node_protocol_keys(parsed):
        return parsed

    response = parsed.get("response")
    tools = parsed.get("tools")
    if not isinstance(response, str):
        response = ""
    if not isinstance(tools, list):
        tools = []
    if not response and not tools:
        return parsed

    normalized = dict(parsed)
    normalized["response"] = response
    normalized["tools"] = tools
    normalized["node_complete"] = bool(response) and not bool(tools)
    normalized["need_update_node"] = False
    graph_nodes = normalized.get("task_graph_nodes")
    normalized["task_graph_nodes"] = graph_nodes if isinstance(graph_nodes, list) else []
    return normalized


def _has_node_protocol_keys(parsed: Any) -> bool:
    return isinstance(parsed, dict) and any(
        key in parsed for key in _NODE_PROTOCOL_CONTROL_KEYS
    )


def _summarize_node_results(node: Any, limit: int = 800) -> str:
    """节点迭代预算用尽时，基于已有 response/tool_results 生成收尾摘要。"""
    parts: List[str] = []
    existing = getattr(node, "response", "") or ""
    if isinstance(existing, str) and existing.strip():
        parts.append(existing.strip())
    for tool_result in getattr(node, "tool_results", []) or []:
        text = str(tool_result.get("result", "") or "").strip()
        if not text:
            continue
        name = tool_result.get("tool", "tool")
        parts.append(f"[{name}] {text}")
    summary = "\n".join(parts)
    if len(summary) > limit:
        summary = summary[:limit].rstrip() + "\n…（迭代预算用尽，输出已截断）"
    return summary


def _try_strict_json_object(text: str) -> Optional[Dict[str, Any]]:
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _try_repaired_json_object(text: str) -> Optional[Dict[str, Any]]:
    try:
        import json_repair
    except ImportError:
        return None
    try:
        parsed = json_repair.loads(text)
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) else None


def parse_node_llm_response(content: str) -> Dict[str, Any]:
    """解析节点执行阶段的 LLM 响应。

    顺序：严格 JSON → json_repair → 顶层字段容错解析；每轮后补齐漏写的控制字段。
    json_repair 可能把「字符串内裸双引号」截断成残缺 dict（只剩 reason/date），
    因此只有包含节点协议控制字段的结果才会被采纳。
    """
    text = (content or "").strip()
    if not text:
        return {}
    cleaned = _strip_markdown_fences(text)

    for parser in (
        _try_strict_json_object,
        _try_repaired_json_object,
        _parse_tolerant_json_object,
    ):
        parsed = _normalize_node_protocol(parser(cleaned))
        if _has_node_protocol_keys(parsed):
            return parsed

    return {_PARSE_ERROR_KEY: True, _PARSE_ERROR_RAW_KEY: content}


class AgentOrchestrator:
    """Three-phase orchestrator with DAG task graph."""

    def __init__(
        self,
        llm_backend: LLMBackend,
        config: AgentConfig,
        event_sink: EventSink,
        intent_provider: IntentProvider,
        tool_registry: ToolRegistry,
        event_bus: LlmEventBus,
        log: Optional[LogSink] = None,
        refresh_config: Optional[Callable[[], AgentConfig]] = None,
    ):
        """全部依赖由 Host 组合根显式注入（P4），无默认回退。

        注入端口：LLMBackend / AgentConfig / EventSink / IntentProvider /
        ToolRegistry / LlmEventBus（请求上下文 + LLM 事件流，核心必填）；
        可选扩展点：LogSink（默认 NullLogSink 静默）、refresh_config（热重载配置）。
        """
        self.llm: LLMBackend = llm_backend
        self._config: AgentConfig = config
        self._event_sink: EventSink = event_sink
        self._intent_provider: IntentProvider = intent_provider
        self._tools: ToolRegistry = tool_registry
        self._events: LlmEventBus = event_bus
        self._log: LogSink = log or NullLogSink()
        self._refresh_config: Optional[Callable[[], AgentConfig]] = refresh_config
        self._active_states: Dict[str, AgentState] = {}
        self._states_lock = threading.Lock()
        self._graphs: Dict[str, TaskGraph] = {}
        self._graphs_lock = threading.Lock()
        # Option B: which node is currently allowed to stream to frontend
        self._stream_node_id: Dict[str, str] = {}
        self._stream_lock = threading.Lock()
        # Per-request token estimators (created via create_estimator_for_config)
        self._estimators: Dict[str, TokenEstimator] = {}
        self._estimators_lock = threading.Lock()
        self._usage_lock = threading.Lock()

    # ═══════════════════════════════════════════════════════════════
    # Public API (backward-compatible)
    # ═══════════════════════════════════════════════════════════════

    def process_request(
        self,
        user_request: str,
        request_id: Optional[str] = None,
        forced_intent: str = "auto",
        context_injections: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Main entry point — process a user request end-to-end.

        context_injections: 可选——host 侧预渲染的上下文注入（如 Thinking
        意图的 Helix.md 画像/日期时间/地点等纯文本，见 modules/host/
        helix_profile.build_injections），经 state 透传到对应规划提示词模板。
        """
        if not request_id:
            request_id = f"req_{uuid.uuid4().hex[:12]}"

        self._events.set_request_context(request_id)
        self._log.section(f"Processing Request: {request_id}")
        self._log.info(f"User request: {user_request[:200]}")

        state = create_initial_state(user_request, request_id)
        state["forced_intent"] = forced_intent
        state["context_injections"] = context_injections or {}
        with self._states_lock:
            self._active_states[request_id] = state

        try:
            # ── Phase 1: Task Planning ────────────────────────────
            planning_result = self._task_planning(state)
            if state.get("error"):
                return self._error_response(state)

            if planning_result.get("task_complete"):
                # 直接回答，不需要节点执行
                state["final_result"] = planning_result.get("response", "")
                state["orchestrator_phase"] = "done"
                self._event_sink.emit(request_id, state, completed=True)
                self._log.section(f"Request completed (direct): {request_id}")
                return self._build_success_result(state)

            # ── Phase 2: Task Graph Node Loop ─────────────────────
            self._task_graph_node_loop(state)

            # ── Phase 3: Finalizer (optional) ─────────────────────
            if planning_result.get("need_finalizer", True):
                self._task_finalizer(state)
            else:
                # 不需要 finalizer，从节点结果拼接最终结果
                state["final_result"] = self._collect_node_results(state)

            state["orchestrator_phase"] = "done"
            # 推送最终结果（finalizer 的 final_answer 或拼接结果）到前端
            graph = self._get_graph(request_id)
            graph_nodes = graph.to_dict_list() if graph else None
            self._event_sink.emit(request_id, state, graph_nodes=graph_nodes, completed=True)
            result = self._build_success_result(state)
            self._log.section(f"Request completed: {request_id}")
            return result

        except Exception as e:
            self._log.error(f"Orchestrator error: {e}")
            import traceback
            self._log.error(traceback.format_exc())
            state["error"] = str(e)
            state["orchestrator_phase"] = "done"
            graph = self._get_graph(request_id)
            graph_nodes = graph.to_dict_list() if graph else None
            self._event_sink.emit(request_id, state, graph_nodes=graph_nodes)
            return self._error_response(state, str(e))
        finally:
            self._events.cleanup(request_id)
            # 任务结束即释放：前端快速测试页改走"不销毁"方案，无需为已完成任务保留状态与缓冲
            with self._states_lock:
                self._active_states.pop(request_id, None)
            self._event_sink.cleanup(request_id)
            with self._graphs_lock:
                self._graphs.pop(request_id, None)
            with self._stream_lock:
                self._stream_node_id.pop(request_id, None)
            with self._estimators_lock:
                self._estimators.pop(request_id, None)
            self._events.clear_request_context()

    def cancel_request(self, request_id: str) -> bool:
        """Cancel an active request."""
        state = self._active_states.get(request_id)
        if not state:
            return False
        state["cancelled"] = True
        state["orchestrator_phase"] = "done"
        state["error"] = "Cancelled by user"
        # 唤醒等待用户回答的 ask_user 由 Host 侧负责（broker.cancel），HelixCore 不感知 ask_user
        self._log.orchestrate(f"Request {request_id} cancelled by user")
        graph = self._get_graph(request_id)
        graph_nodes = graph.to_dict_list() if graph else None
        self._event_sink.emit(request_id, state, graph_nodes=graph_nodes)
        return True

    def is_cancelled(self, state: AgentState) -> bool:
        return state.get("cancelled", False)

    def get_state(self, request_id: str) -> Optional[Dict[str, Any]]:
        state = self._active_states.get(request_id)
        if not state:
            return None

        graph = self._get_graph(request_id)
        return {
            "request_id": request_id,
            "intent_type": state.get("intent_type"),
            "orchestrator_phase": state.get("orchestrator_phase"),
            "task_graph_nodes": graph.to_dict_list() if graph else [],
            "all_done": graph.is_all_done() if graph else False,
            "final_result": state.get("final_result", ""),
            "generated_files": state.get("generated_files", []),
            "token_usage": state.get("token_usage"),
            "error": state.get("error"),
            "cancelled": state.get("cancelled", False),
        }

    def refresh_llm(self):
        """Refresh LLM backend + runtime config (call after config change)."""
        self.llm.refresh()
        self.update_config()

    def update_config(self, config: Optional[AgentConfig] = None):
        """Hot-reload runtime config. Host may inject a new AgentConfig snapshot."""
        if config is not None:
            self._config = config
        elif self._refresh_config is not None:
            self._config = self._refresh_config()

    # ═══════════════════════════════════════════════════════════════
    # Phase 1 — Task Planning
    # ═══════════════════════════════════════════════════════════════

    def _task_planning(self, state: AgentState) -> Dict[str, Any]:
        """Phase 1: LLM 分解任务为 DAG 节点图。"""
        state["orchestrator_phase"] = "planning"
        self._log.section("Phase 1: Task Planning")

        # 注入可用工具列表，让 LLM 在拆分节点时只选择真实存在的工具
        tool_definitions = self._build_tool_definitions()

        # 意图配置（Helix.json intents.*），用于动态注入规划提示词的意图列表
        intents_cfg = self._intent_provider.get_registered_intents()

        forced_intent = state.get("forced_intent", "auto")
        # host 侧预渲染的上下文注入（process_request 经 context_injections 透传）：
        # Thinking 规划使用画像/日期时间/地点，其余意图仅使用日期时间
        injections = state.get("context_injections") or {}
        datetime_text = injections.get("datetime", "")
        if forced_intent == THINKING_INTENT_ID:
            # Thinking 固定内部意图：专用规划提示词（被动接收·事件驱动）；
            # 画像/日期时间/地点由 host 侧预渲染后经 context_injections 注入
            system_prompt = build_thinking_planning_system_prompt(
                agent_profile=injections.get("agent_profile", ""),
                datetime_text=datetime_text,
                location_text=injections.get("location", ""),
                tools=tool_definitions,
            )
            self._log.agent_to_llm(
                f"Forced intent={forced_intent}, planning task graph (Thinking)..."
            )
        elif forced_intent != "auto":
            # 已知 intent，直接用对应 system prompt 规划
            system_prompt = self._get_system_prompt(
                forced_intent, intents_cfg, tool_definitions,
                datetime_text=datetime_text,
            )
            self._log.agent_to_llm(f"Forced intent={forced_intent}, planning task graph...")
        else:
            # 规划 system prompt 内含 JSON 示例的裸花括号，不能用 .format()，用占位符替换
            system_prompt = build_system_prompt_task_planning(
                intents_cfg, tools=tool_definitions, datetime_text=datetime_text,
            )
            self._log.agent_to_llm("Sending request to LLM for task planning...")

        # 规划阶段提问：LLM 无法规划时经顶层 tools 调用 ask_user，回答追加进上下文重新规划
        # （上限 llm.planning_max_ask_rounds 轮）；通道无 ask_user 工具时轮数归零 ——
        # 提示词已裁剪提问段，LLM 即便回传顶层 tools 也直接忽略
        max_ask_rounds = (
            self._config.planning_max_ask_rounds
            if has_ask_user_tool(tool_definitions)
            else 0
        )
        planning_sampling = self._config.get_graph_sampling("planning")
        planning_context = state["user_request"]
        for ask_round in range(max_ask_rounds + 1):
            if forced_intent == THINKING_INTENT_ID:
                user_prompt = render_thinking_planning_user_prompt(
                    tool_definitions
                ).format(
                    user_request=planning_context,
                    json_contract=COMMON_JSON_CONTRACT,
                    intent_enum=THINKING_INTENT_ID,
                )
            else:
                user_prompt = render_planning_user_prompt(tool_definitions).format(
                    user_request=planning_context,
                    json_contract=COMMON_JSON_CONTRACT,
                    intent_enum=build_intent_enum(intents_cfg),
                )

            # 检查 token 预算
            if not self._check_token_budget(
                state["request_id"], system_prompt, user_prompt
            ):
                state["error"] = "Prompt exceeds max_input_tokens limit at planning phase"
                self._log.error(state["error"])
                return {"task_complete": True, "response": state["error"]}

            response = self.llm.ask_json(
                prompt=user_prompt,
                system_prompt=system_prompt,
                temperature=planning_sampling.temperature,
                top_p=planning_sampling.top_p,
            )

            self._record_usage(
                state,
                f"{system_prompt}\n\n{user_prompt}",
                json.dumps(response, ensure_ascii=False),
            )

            ask_tools = [
                t for t in (response.get("tools") or [])
                if isinstance(t, dict) and t.get("name") == "ask_user"
            ]
            if ask_tools and ask_round < max_ask_rounds:
                for i, tc in enumerate(ask_tools):
                    fake_tc = {
                        "name": "ask_user",
                        "arguments": tc.get("arguments", {}),
                        "id": f"planning_ask_{ask_round}_{i}",
                    }
                    result = self._execute_tool_call(state, fake_tc)
                    planning_context = (
                        f"{planning_context}\n\n[规划阶段补充信息]\n{result}"
                    )
                self._log.llm_decision(
                    f"Planning asked user {len(ask_tools)} question(s), "
                    "re-planning with answers..."
                )
                continue
            break

        # 解析结果
        if forced_intent != "auto":
            intent_type = forced_intent
        else:
            intent_type = response.get("intent_type", GENERIC_INTENT_ID)
            if intent_type not in self._intent_provider.get_enabled_intent_ids():
                intent_type = GENERIC_INTENT_ID

        state["intent_type"] = intent_type
        self._log.llm_decision(f"Intent: {intent_type}")

        task_complete = response.get("task_complete", False)
        if task_complete:
            direct_response = response.get("response", "")
            self._log.llm_decision(f"Task complete (direct): {direct_response[:100]}")
            state["final_result"] = direct_response
            return {
                "task_complete": True,
                "response": direct_response,
                "intent_type": intent_type,
                "need_finalizer": False,
            }

        # 创建 TaskGraph
        nodes = response.get("task_graph_nodes", [])
        if not nodes:
            # 保底：创建一个默认节点
            nodes = [{
                "id": "node_1",
                "title": f"Process: {state['user_request'][:100]}",
                "depends": [],
                "can_parallel": False,
            }]

        max_updates = self._config.max_graph_updates
        graph = TaskGraph(nodes=nodes, max_graph_updates=max_updates)

        with self._graphs_lock:
            self._graphs[state["request_id"]] = graph

        need_finalizer = response.get("need_finalizer", True)
        reason = response.get("reason", "")

        self._log.llm_decision(
            f"Graph created: {len(nodes)} nodes, "
            f"need_finalizer={need_finalizer}, reason={reason[:100]}"
        )

        graph_nodes = graph.to_dict_list()
        self._event_sink.emit(state["request_id"], state, graph_nodes=graph_nodes)

        return {
            "task_complete": False,
            "intent_type": intent_type,
            "need_finalizer": need_finalizer,
            "reason": reason,
        }

    # ═══════════════════════════════════════════════════════════════
    # Phase 2 — Task Graph Node Loop
    # ═══════════════════════════════════════════════════════════════

    def _task_graph_node_loop(self, state: AgentState):
        """Phase 2: 循环执行 DAG 节点，直到全部完成。"""
        state["orchestrator_phase"] = "node_loop"
        self._log.section("Phase 2: Task Graph Node Loop")

        graph = self._get_graph(state["request_id"])
        if not graph:
            state["error"] = "No task graph found"
            return

        parallel_count = self._config.node_parallel_count

        while not graph.is_all_done():
            if self.is_cancelled(state):
                self._log.orchestrate("Node loop cancelled by user")
                break

            # 找出所有 Ready 节点
            ready_nodes = graph.get_ready_nodes()
            if not ready_nodes:
                # 没有 Ready 节点但也没全部完成 → 检查是否卡死
                if graph.get_running_count() == 0:
                    self._log.orchestrate("No ready or running nodes — graph may be stuck or all done")
                    break
                # 有 Running 但还没 Ready → 等下一个循环
                self._log.orchestrate(f"Waiting for {graph.get_running_count()} running node(s)...")
                self._event_sink.emit(state["request_id"], state, graph_nodes=graph.to_dict_list())
                # 没有 Ready 节点会无限空转，加个安全等待
                import time
                time.sleep(0.1)
                continue

            # 根据并行配置选择执行节点
            nodes_to_run = ready_nodes[:parallel_count]

            # 对没有 can_parallel 标记的，只跑一个
            all_non_parallel = all(not n.can_parallel for n in nodes_to_run)
            if all_non_parallel and len(nodes_to_run) > 1:
                nodes_to_run = nodes_to_run[:1]

            self._log.orchestrate(
                f"Running {len(nodes_to_run)} node(s): "
                + ", ".join(f"{n.id}[{n.title[:30]}]" for n in nodes_to_run)
            )

            # 串行执行或启动线程执行
            if len(nodes_to_run) == 1:
                node = nodes_to_run[0]
                self._set_stream_node(state["request_id"], node.id)
                graph.set_node_running(node.id)
                self._event_sink.emit(state["request_id"], state, graph_nodes=graph.to_dict_list())
                self._execute_node(state, node)
            else:
                threads = []
                for node in nodes_to_run:
                    graph.set_node_running(node.id)

                # 第一个节点流式，其他静默
                nodes_to_run[0].can_parallel = True  # 确保被标记
                self._set_stream_node(state["request_id"], nodes_to_run[0].id)
                self._event_sink.emit(state["request_id"], state, graph_nodes=graph.to_dict_list())

                for i, node in enumerate(nodes_to_run):
                    is_stream = (i == 0)
                    t = threading.Thread(
                        target=self._execute_node,
                        args=(state, node),
                        kwargs={"emit_stream": is_stream},
                        daemon=True,
                    )
                    threads.append(t)
                    t.start()

                for t in threads:
                    t.join()

            self._clear_stream_node(state["request_id"])
            self._event_sink.emit(state["request_id"], state, graph_nodes=graph.to_dict_list())

        self._log.orchestrate("Task Graph Node Loop completed.")

    def _execute_node(
        self,
        state: AgentState,
        node: Any,
        emit_stream: bool = True,
    ):
        """执行单个节点（内部 tool-calling 循环）。"""
        request_id = state["request_id"]
        # 并行节点线程没有外层 process_request 设置的上下文，这里补设，
        # 使工具（如 ask_user）能通过 get_request_context 拿到 request_id
        self._events.set_request_context(request_id)
        tool_definitions = self._build_tool_definitions()
        intents_cfg = self._intent_provider.get_registered_intents()
        # 可用工具列表由 get_node_system_prompt 注入 {available_tools} 占位符，
        # 已包含在 system_prompt 内，预算检查直接按 system_prompt 计算。
        # 当前日期时间经 context_injections 注入，供节点做时效性核查。
        system_prompt = get_node_system_prompt(
            state["intent_type"], intents_cfg, tools=tool_definitions,
            datetime_text=(state.get("context_injections") or {}).get("datetime", ""),
        )
        execution_sampling = self._config.get_graph_sampling("execution")
        max_iterations = max(1, int(self._config.max_node_iterations))

        # 重置节点的 conversation history
        node.node_conversation_history = []

        # planning 阶段预计划的初始 tool calls：直接执行，再进入 LLM 迭代。
        # 结果仅记录进 tool_results（由 ## Tool Results History 呈现）；
        # Latest Node Graph Execution Conversation 只保留每次 LLM 的回复。
        if node.initial_tool_calls and not node.tool_results:
            for i, tc in enumerate(node.initial_tool_calls):
                name = tc.get("name", "")
                arguments = tc.get("arguments", {})
                fake_tc = dict(tc)
                fake_tc.setdefault("id", f"node_{node.id}_pre{i}")
                result = self._execute_tool_call(state, fake_tc)
                node.tool_results.append({
                    "tool": name,
                    "arguments": arguments,
                    "result": result if result else "",
                })
            self._log.orchestrate(
                f"Node {node.id}: executed {len(node.initial_tool_calls)} "
                "pre-planned tool call(s)"
            )

        iteration = 0
        parse_retry_count = 0
        while True:
            iteration += 1
            if self.is_cancelled(state):
                break

            graph = self._get_graph(request_id)
            if not graph:
                break

            # 节点迭代硬上限：避免“再核实一轮”无限延长任务。
            if iteration > max_iterations:
                summary = _summarize_node_results(node)
                if summary:
                    self._log.warning(
                        f"Node {node.id}: iteration budget ({max_iterations}) exhausted, "
                        "finalizing with available results"
                    )
                    node.reason = "节点迭代预算用尽，基于已获取结果收尾"
                    graph.set_node_done(node.id, summary)
                    self._event_sink.emit(
                        request_id,
                        state,
                        graph_nodes=graph.to_dict_list(),
                        node_result={
                            "node_id": node.id,
                            "node_title": node.title,
                            "response": summary,
                        },
                    )
                else:
                    err = (
                        f"Node {node.id}: iteration budget ({max_iterations}) "
                        "exhausted without any result"
                    )
                    self._log.error(err)
                    graph.set_node_failed(node.id, err)
                break

            # 构造 prompt
            graph_state_str = graph.get_graph_state_string(node.id)
            conv = self._format_node_conversation(node)
            tool_results_str = self._format_tool_results(node)
            node_iteration_str = (
                f"- Current iteration: {iteration} / {max_iterations}\n"
                f"- Remaining iterations: {max(0, max_iterations - iteration)}\n"
                "- 到达上限前必须收尾；禁止以“再核实一轮”为由继续调用工具"
            )

            user_prompt = USER_PROMPT_NODE_EXECUTION.format(
                user_request=state["user_request"],
                node_id=node.id,
                node_title=node.title,
                initial_tool_calls=self._format_initial_tool_calls(node),
                tool_results=tool_results_str,
                conversation_history=conv,
                graph_state=graph_state_str,
                node_iteration=node_iteration_str,
                json_contract=NODE_JSON_CONTRACT,
            )

            # 检查 token 预算：system_prompt（含可用工具段）+ 完整 user_prompt
            if not self._check_token_budget(
                request_id,
                system_prompt,
                user_prompt,
            ):
                err = f"Node {node.id}: prompt exceeds max_input_tokens limit"
                self._log.error(err)
                graph.set_node_failed(node.id, err)
                break

            self._log.agent_to_llm(
                f"Node {node.id} iter {iteration}: calling LLM "
                f"{'(streaming)' if emit_stream else '(silent)'}..."
            )

            # 调用 LLM（带工具）；工具列表已由 get_node_system_prompt 注入 system_prompt
            llm_response = self.llm.ask_with_tools(
                prompt=user_prompt,
                system_prompt=system_prompt,
                emit_stream=emit_stream,
                temperature=execution_sampling.temperature,
                top_p=execution_sampling.top_p,
            )

            # 统计该节点 LLM 调用的输入/输出 token
            self._record_usage(
                state,
                f"{system_prompt}\n\n{user_prompt}",
                llm_response.content,
            )

            # 解析响应
            response_data = self._parse_llm_response(llm_response.content)
            node.node_conversation_history.append({
                "role": "assistant",
                "content": llm_response.content,
            })

            # 检查 tool_calls（LLM 可能通过 OpenAI 原生 tool calling 返回）
            tool_calls = llm_response.tool_calls or response_data.get("tool_calls", [])
            if tool_calls:
                for tc in tool_calls:
                    name = tc.get("name", "")
                    arguments = tc.get("arguments", {})
                    result = self._execute_tool_call(state, tc)
                    node.tool_results.append({
                        "tool": name,
                        "arguments": arguments,
                        "result": result if result else "",
                    })
                continue

            # JSON 解析失败：先重试一次（附带纠错提示），仍失败才判定节点失败
            if response_data.get(_PARSE_ERROR_KEY):
                raw = response_data.get(_PARSE_ERROR_RAW_KEY, "")
                if parse_retry_count < _MAX_JSON_PARSE_RETRIES:
                    parse_retry_count += 1
                    self._log.warning(
                        f"Node {node.id} iter {iteration}: invalid JSON response "
                        f"(len={len(raw)}), retrying "
                        f"({parse_retry_count}/{_MAX_JSON_PARSE_RETRIES})"
                    )
                    preview = raw[:500].replace("\n", " ")
                    node.node_conversation_history.append({
                        "role": "user",
                        "content": (
                            "上一条响应无法解析为合法节点 JSON，系统无法确认节点是否完成。"
                            f"已提取到的 response 前 500 字：{preview}\n"
                            "请只返回一个最小 JSON 对象，包含 "
                            '{"node_complete": true/false, "tools": [], '
                            '"need_update_node": false, "response": "..."}，'
                            "不要重复长文，不要输出 reason。"
                        ),
                    })
                    continue
                err = "LLM response is not valid JSON (parse failed)"
                self._log.error(f"Node {node.id} iter {iteration}: {err}")
                graph.set_node_failed(node.id, err)
                break

            # 通过 JSON 协议工具调用
            json_tools = response_data.get("tools", [])
            if not isinstance(json_tools, list):
                self._log.error(
                    f"Node {node.id}: `tools` is {type(json_tools).__name__}, "
                    "expected list — ignored"
                )
                json_tools = []
            if json_tools:
                # 批量执行所有工具
                for tc in json_tools:
                    name = tc.get("name", "")
                    arguments = tc.get("arguments", {})
                    fake_tc = {"name": name, "arguments": arguments, "id": f"node_{node.id}_t{iteration}_{len(node.tool_results)}"}
                    result = self._execute_tool_call(state, fake_tc)
                    node.tool_results.append({
                        "tool": name,
                        "arguments": arguments,
                        "result": result if result else "",
                    })
                continue

            # 判断节点完成情况
            node_complete = response_data.get("node_complete", False)
            node_response = response_data.get("response", "")
            node_reason = response_data.get("reason", "")

            if node_complete:
                node.reason = node_reason
                # response 为空时，用 reason 兜底
                if not node_response:
                    node_response = node_reason
                    self._log.warning(
                        f"Node {node.id}: node_complete=true but response is empty, "
                        "falling back to reason"
                    )
                graph.set_node_done(node.id, node_response)
                self._log.llm_decision(
                    f"Node {node.id} completed: {node_response[:100]}"
                )
                # 节点结果（LLM response 字段）推送到前端"最终结果"窗口
                self._event_sink.emit(
                    request_id,
                    state,
                    graph_nodes=graph.to_dict_list(),
                    node_result={
                        "node_id": node.id,
                        "node_title": node.title,
                        "response": node_response,
                    },
                )
                break

            # 检查是否需要更新图
            need_update = response_data.get("need_update_node", False)
            if need_update:
                new_nodes = response_data.get("task_graph_nodes", [])
                if new_nodes and not graph.has_reached_max_updates():
                    self._log.llm_decision(
                        f"Node {node.id}: updating graph with {len(new_nodes)} nodes"
                    )
                    graph.update_from_nodes(new_nodes)

                    # 检查当前节点在新图中是否还存在
                    # update_from_nodes 将消失的节点设为 FAILED，但仍保留在 _nodes 中
                    current = graph.get_node(node.id)
                    if current is None or current.state == NodeState.FAILED:
                        # LLM 返回的 reason 即为当前节点失败的原因，
                        # 覆盖 update_from_nodes 写入的占位错误 "Removed by graph update"
                        fail_reason = (
                            response_data.get("reason", "") or "Removed by graph update"
                        )
                        graph.set_node_failed(node.id, fail_reason)
                        self._log.orchestrate(
                            f"Node {node.id} removed by graph update → Failed: "
                            f"{fail_reason}"
                        )
                        break

                    # 当前节点仍在新图中：LLM 复用了本节点 id 作为替代路径节点。
                    # 清空旧路径执行上下文（失败的 tool 结果、旧初始工具），
                    # 状态回 PENDING，由主循环按新图的 title/初始工具重新调度执行。
                    self._log.orchestrate(
                        f"Node {node.id} kept in updated graph → reset & re-execute"
                    )
                    current.state = NodeState.PENDING
                    current.tool_results = []
                    current.node_conversation_history = []
                    current.retry_count = 0
                    break
                elif not new_nodes:
                    self._log.error(
                        f"Node {node.id}: need_update_node=true but no nodes provided"
                    )
                    graph.set_node_failed(node.id, "Graph update with no nodes")
                    break
                else:
                    self._log.error(f"Node {node.id}: max graph updates reached")
                    graph.set_node_failed(node.id, "Max graph updates reached")
                    break

            # 既没有 tools、node_complete、need_update_node → 视为失败
            self._log.error(
                f"Node {node.id} iter {iteration}: no tools/complete/update "
                f"— marking failed"
            )
            graph.set_node_failed(
                node.id,
                "No tool calls or completion from LLM"
            )
            break

    # ═══════════════════════════════════════════════════════════════
    # Phase 3 — Finalizer
    # ═══════════════════════════════════════════════════════════════

    def _task_finalizer(self, state: AgentState):
        """Phase 3: 将所有节点结果汇总为最终答案。"""
        state["orchestrator_phase"] = "finalizing"
        self._log.section("Phase 3: Finalizer")

        graph = self._get_graph(state["request_id"])
        if not graph:
            state["final_result"] = self._collect_node_results(state)
            return

        graph_summary = graph.get_summary_for_finalizer()
        user_prompt = USER_PROMPT_FINALIZER.format(
            user_request=state["user_request"],
            graph_summary=graph_summary,
            json_contract=COMMON_JSON_CONTRACT,
        )

        intents_cfg = self._intent_provider.get_registered_intents()
        finalizer_system_prompt = get_finalizer_system_prompt(
            state.get("intent_type", ""), intents_cfg,
            datetime_text=(state.get("context_injections") or {}).get("datetime", ""),
        )

        if not self._check_token_budget(
            state["request_id"], finalizer_system_prompt, user_prompt
        ):
            self._log.error("Finalizer prompt exceeds max_input_tokens limit, using raw results")
            state["final_result"] = self._collect_node_results(state)
            return

        self._log.agent_to_llm("Requesting final summary from LLM...")
        finalizer_sampling = self._config.get_graph_sampling("finalizer")
        response = self.llm.ask_json(
            prompt=user_prompt,
            system_prompt=finalizer_system_prompt,
            temperature=finalizer_sampling.temperature,
            top_p=finalizer_sampling.top_p,
        )

        self._record_usage(
            state,
            f"{finalizer_system_prompt}\n\n{user_prompt}",
            json.dumps(response, ensure_ascii=False),
        )

        final_answer = response.get("final_answer", response.get("response", ""))
        state["final_result"] = final_answer or self._collect_node_results(state)
        self._log.llm_decision(f"Final summary generated ({len(state['final_result'])} chars)")

        # 方案 A2：finalizer 声明的输出文件（契约字段 generated_files: string[]）。
        # 声明仅为补充，不替代 A1 工具级收集；所有路径仍须真实存在才采纳。
        declared = response.get("generated_files") or []
        if not isinstance(declared, list):
            self._log.error(
                f"Finalizer contract violation: generated_files "
                f"is {type(declared).__name__}, expected list"
            )
            declared = []
        declared_paths = [p for p in declared if isinstance(p, str)]
        if len(declared_paths) != len(declared):
            self._log.error(
                f"Finalizer contract violation: {len(declared) - len(declared_paths)} "
                "non-string entries dropped from generated_files"
            )
        self._merge_generated_files(state, declared_paths)
        if declared_paths:
            self._log.llm_decision(
                f"Finalizer declared {len(declared_paths)} file(s); "
                f"total generated_files={len(state.get('generated_files', []))}"
            )

    # ═══════════════════════════════════════════════════════════════
    # Helpers
    # ═══════════════════════════════════════════════════════════════

    def _get_graph(self, request_id: str) -> Optional[TaskGraph]:
        with self._graphs_lock:
            return self._graphs.get(request_id)

    def _set_stream_node(self, request_id: str, node_id: str):
        with self._stream_lock:
            self._stream_node_id[request_id] = node_id

    def _clear_stream_node(self, request_id: str):
        with self._stream_lock:
            self._stream_node_id.pop(request_id, None)

    def _get_system_prompt(
        self,
        intent_type: str,
        intents_cfg: dict,
        tools: Optional[List[ToolDefinition]] = None,
        datetime_text: str = "",
    ) -> str:
        """构建强制指定意图时的规划 system prompt（动态意图列表 + 领域指引）。"""
        return build_system_prompt_task_planning(
            intents_cfg, forced_intent=intent_type, tools=tools,
            datetime_text=datetime_text,
        )

    def _build_tool_definitions(self) -> List[ToolDefinition]:
        tool_definitions = []
        for tool in self._tools.get_enabled_tools():
            tool_definitions.append(ToolDefinition(
                name=tool.name,
                description=tool.description,
                parameters=tool.parameters,
            ))
        return tool_definitions

    def _create_estimator(self):
        """Build the token estimator for the current LLM config.

        Orchestrator LLM calls stream through ai_engine, so
        create_estimator_for_config is called with streaming=True (for
        Ollama this picks the HF → tiktoken → simple chain, since litellm
        drops usage on the stream path).
        """
        provider, model = self.llm.get_provider_model()
        return create_estimator_for_config(
            provider=provider,
            model=model,
            streaming=True,
            log=self._log,
        )

    def _get_estimator(self, request_id: str):
        with self._estimators_lock:
            estimator = self._estimators.get(request_id)
        if estimator is None:
            estimator = self._create_estimator()
            with self._estimators_lock:
                self._estimators[request_id] = estimator
        return estimator

    def _record_usage(self, state: AgentState, input_text: str, output_text: str):
        """Estimate one LLM call's input/output tokens and accumulate totals.

        Updates ``state["token_usage"]`` with the last call's counts
        (current) and the request-wide sums (total), then immediately pushes
        a fresh status snapshot through the injected ``event_sink`` so the
        frontend's token stats refresh after every single LLM call — not
        only at node/request completion. HelixCore 与 Host 已解耦：此处仅经
        AgentOrchestrator 构造时由 Host 注入的 EventSink 端口发送，不依赖
        任何 Host 侧具体实现（规划阶段图尚未创建时 graph 为 None，前端按
        planning 占位展示，无副作用）。
        """
        estimator = self._get_estimator(state["request_id"])
        usage = estimator.estimate_usage(input_text, output_text)
        usage_state = state.setdefault(
            "token_usage",
            {
                "input_tokens": 0,
                "output_tokens": 0,
                "total_input_tokens": 0,
                "total_output_tokens": 0,
                "tokenizer": "",
            },
        )
        with self._usage_lock:
            usage_state["input_tokens"] = usage.input_tokens
            usage_state["output_tokens"] = usage.output_tokens
            usage_state["total_input_tokens"] = (
                usage_state.get("total_input_tokens", 0) + usage.input_tokens
            )
            usage_state["total_output_tokens"] = (
                usage_state.get("total_output_tokens", 0) + usage.output_tokens
            )
            usage_state["tokenizer"] = estimator.__class__.__name__
            # 持锁 emit：status_events 序列化快照时读取 token_usage，
            # 锁内推送避免并行节点线程并发写同一 dict 导致读到不一致的中间值。
            graph = self._get_graph(state["request_id"])
            self._event_sink.emit(
                state["request_id"],
                state,
                graph_nodes=graph.to_dict_list() if graph else None,
            )

    def _check_token_budget(self, request_id: str, *text_parts: str) -> bool:
        """用 tokenizer 计算输入 token 是否超过限制。超过返回 False。

        使用当前请求的 token 估算器（按 LLM 配置经 create_estimator_for_config
        选择：HF tokenizer → tiktoken → 字节粗估），与 _record_usage 的统计口径一致。
        """
        max_tokens = self._config.max_input_tokens
        estimator = self._get_estimator(request_id)
        estimated = sum(estimator.count_tokens(p) for p in text_parts)
        if estimated > max_tokens:
            self._log.error(
                f"Token budget exceeded: ~{estimated} estimated "
                f"({estimator.__class__.__name__}) > {max_tokens} max"
            )
            return False
        return True

    def _parse_llm_response(self, content: str) -> Dict[str, Any]:
        parsed = parse_node_llm_response(content)
        if parsed.get(_PARSE_ERROR_KEY):
            raw = parsed.get(_PARSE_ERROR_RAW_KEY, "")
            self._log.error(
                f"_parse_llm_response: invalid JSON (len={len(raw)}), "
                f"preview={raw[:200]!r}"
            )
        return parsed

    def _merge_generated_files(self, state: AgentState, paths: List[str]) -> None:
        """Merge candidate file paths into state["generated_files"].

        Shared gate for both collection schemes: every declared path must be
        a real file on disk (os.path.isfile), and duplicates are dropped.

        路径基准：相对路径直接按进程 cwd 解析（os.path.abspath）——write_file
        等工具写入相对路径时同样落在 cwd 下，写入与解析共用同一基准，天然
        自洽；部署时服务从项目根启动，cwd 即 Helix.py 所在目录。绝对路径
        原样校验。
        """
        existing = set(state.get("generated_files", []))
        for path in paths:
            if not path:
                continue
            cleaned = path.strip().strip('"').strip("'")
            if not cleaned:
                continue
            if not os.path.isabs(cleaned):
                cleaned = os.path.abspath(cleaned)
            if os.path.isfile(cleaned) and cleaned not in existing:
                existing.add(cleaned)
                state.setdefault("generated_files", []).append(cleaned)

    def _collect_generated_files(
        self, state: AgentState, name: str, result: Any
    ) -> None:
        """Collect files written by whitelisted tools into state["generated_files"].

        方案 A1：白名单工具直接取返回值 —— save_code / create_ppt 返回绝对
        路径，image_download 返回路径列表；write_file 返回固定格式文本
        ("File written: <path> (N bytes)")，按格式提取。统一经
        _merge_generated_files 做真实文件校验与去重，避免误报。
        """
        if name not in FILE_GENERATING_TOOLS:
            return

        if name == "write_file":
            if not isinstance(result, str):
                return
            m = _WRITE_FILE_PATH_RE.match(result.strip())
            if not m:
                return
            candidates = [m.group(1)]
        elif isinstance(result, str):
            candidates = [result]
        elif isinstance(result, list):
            candidates = [p for p in result if isinstance(p, str)]
        else:
            return

        self._merge_generated_files(state, candidates)

    def _execute_tool_call(
        self,
        state: AgentState,
        tool_call: Dict[str, Any],
    ) -> str:
        """执行单个工具调用，返回结果文本。"""
        name = tool_call.get("name", "")
        arguments = tool_call.get("arguments", {})
        tc_id = tool_call.get("id", "")
        self._log.tool_call(
            f"Executing tool: {name}({json.dumps(arguments, ensure_ascii=False)})"
        )

        result_text = ""
        try:
            # 特殊处理 web_search / image_search（保持向后兼容）
            if name == "web_search":
                query = arguments.get("query", "")
                result_text = self._tools.call_tool(
                    "web_search", {"query": query}
                )
                results = json.loads(result_text) if result_text else []
                urls = [r["url"] for r in results if r.get("url")]
                state["urls_to_fetch"] = urls
                self._emit_tool_result(tc_id, name, f"搜索到 {len(results)} 条结果")
            elif name == "image_search":
                query = arguments.get("query", "")
                max_results = arguments.get("max_results", 5)
                result_text = self._tools.call_tool(
                    "image_search",
                    {"query": query, "max_results": max_results},
                )
                results = json.loads(result_text) if result_text else []
                urls = [r["url"] for r in results if r.get("url")]
                state["urls_to_fetch"].extend(urls)
                self._emit_tool_result(
                    tc_id, name, f"搜索到 {len(results)} 张图片"
                )
            else:
                result_text = self._tools.call_tool(name, arguments)
                self._collect_generated_files(state, name, result_text)
                preview = (
                    result_text[:500] + "..."
                    if len(result_text) > 500
                    else result_text
                )
                self._emit_tool_result(tc_id, name, preview)
        except Exception as e:
            self._log.error(f"Tool execution failed: {name}: {e}")
            self._emit_tool_result(tc_id, name, f"错误: {e}")
            result_text = f"Error: {e}"

        return result_text

    def _emit_tool_result(
        self, tc_id: str, name: str, result_preview: str
    ):
        """Emit a tool_call_result event to the SSE stream."""
        request_id = self._events.get_request_context()
        if request_id:
            self._events.emit(request_id, {
                "type": "tool_call_result",
                "id": tc_id,
                "name": name,
                "result": result_preview,
            })

    def _format_node_conversation(self, node: Any) -> str:
        """格式化节点的 conversation history 用于 prompt。

        仅保留每次 LLM 的回复（assistant）；内容完整不截断，
        避免 LLM 因结果被截断而误判执行失败。
        """
        history = getattr(node, "node_conversation_history", [])
        if not history:
            return "(no conversation yet)"
        parts = []
        for msg in history[-6:]:  # 只保留最近 6 条
            role = msg.get("role", "unknown")
            content = msg.get("content", "")
            parts.append(f"[{role}]: {content}")
        return "\n\n".join(parts)

    def _format_tool_results(self, node: Any) -> str:
        """格式化节点上的 tool 执行结果（含初始调用与各迭代调用）。

        每条记录两行：第一行为完整工具调用（工具名 + JSON 参数），
        第二行为完整结果内容（不截断，避免 LLM 误判执行失败）。
        """
        results = getattr(node, "tool_results", [])
        if not results:
            return "(no tool results yet)"
        parts = []
        for r in results[-10:]:  # 最近 10 条
            tool_name = r.get("tool", "?")
            args_str = json.dumps(r.get("arguments", {}), ensure_ascii=False)
            result = r.get("result", "")
            parts.append(f"{tool_name}({args_str})\n{result}")
        return "\n\n".join(parts)

    def _format_initial_tool_calls(self, node: Any) -> str:
        """格式化节点预计划的初始工具调用（Current Node 段与 conversation 注入）。"""
        calls = getattr(node, "initial_tool_calls", []) or []
        if not calls:
            return "(none)"
        parts = []
        for tc in calls:
            name = tc.get("name", "?")
            args_str = json.dumps(tc.get("arguments", {}), ensure_ascii=False)
            if len(args_str) > 200:
                args_str = args_str[:200] + "..."
            parts.append(f"{name}({args_str})")
        return ", ".join(parts)

    def _collect_node_results(self, state: AgentState) -> str:
        """当不需要 finalizer 时，从图节点收集结果。"""
        graph = self._get_graph(state["request_id"])
        if not graph:
            return ""
        lines = []
        for node in graph.to_dict_list():
            status = node.get("state", "")
            resp = node.get("response", "")
            err = node.get("error", "")
            if resp:
                lines.append(f"## {node.get('title', '')}\n{resp}")
            if err:
                lines.append(f"## {node.get('title', '')} (Failed)\n{err}")
        return "\n\n".join(lines)

    def _build_success_result(self, state: AgentState) -> Dict[str, Any]:
        return {
            "success": True,
            "request_id": state.get("request_id", ""),
            "intent_type": state.get("intent_type"),
            "final_result": state.get("final_result", ""),
            "generated_files": state.get("generated_files", []),
            "error": state.get("error"),
            "cancelled": state.get("cancelled", False),
        }

    def _error_response(
        self,
        state: AgentState,
        error_msg: Optional[str] = None,
    ) -> Dict[str, Any]:
        return {
            "success": False,
            "request_id": state.get("request_id", ""),
            "intent_type": state.get("intent_type"),
            "error": error_msg or state.get("error", "Unknown error"),
            "final_result": state.get("final_result", ""),
            "generated_files": state.get("generated_files", []),
        }
