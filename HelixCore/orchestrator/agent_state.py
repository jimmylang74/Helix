"""
Agent State — minimal state dict for the three-phase DAG orchestrator.
"""

import time
from typing import Any, Dict, List, Optional, TypedDict


class AgentState(TypedDict, total=False):
    """Main Agent State for the three-phase DAG orchestrator."""
    user_request: str
    intent_type: str  # 配置中注册的意图 ID（generic 为固定兜底）
    request_id: str
    forced_intent: str

    # 请求开始时刻（epoch 秒）：状态流快照据此计算 elapsed_ms 供前端耗时统计
    started_at: float

    # 外部上下文注入（Thinking 画像/日期时间/地点等 host 预渲染文本）
    context_injections: Dict[str, str]

    # Data collection (set during tool execution)
    urls_to_fetch: List[str]
    fetched_content: List[str]
    generated_files: List[str]

    # Results
    final_result: str
    error: Optional[str]

    # Orchestrator phase
    orchestrator_phase: str  # "planning", "node_loop", "finalizing", "done"

    # Cancellation
    cancelled: bool

    # Token usage tracking (per-call current + request-wide totals)
    token_usage: Dict[str, int]  # input/output current + total


def create_initial_state(user_request: str, request_id: str) -> AgentState:
    """Create initial agent state."""
    return {
        "user_request": user_request,
        "intent_type": "",
        "request_id": request_id,
        "started_at": time.time(),

        "urls_to_fetch": [],
        "fetched_content": [],
        "generated_files": [],

        "final_result": "",
        "error": None,

        "orchestrator_phase": "planning",
        "token_usage": {
            "input_tokens": 0,
            "output_tokens": 0,
            "total_input_tokens": 0,
            "total_output_tokens": 0,
            "tokenizer": "",
        },
    }
