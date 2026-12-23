#!/usr/bin/env python3
"""
WebSearch MCP Server (stdio transport) - proxy to remote provider MCP.

Extracted from the oh-my-openagent plugin's `websearch` MCP
(packages/omo-opencode/src/mcp/websearch.ts). The plugin's MCP is purely a
*remote* config pointing at a hosted provider endpoint:

  - Exa   (default): https://mcp.exa.ai/mcp?tools=web_search_exa
  - Tavily:          https://mcp.tavily.com/mcp/

This server re-exposes that exact remote MCP over stdio (JSON-RPC 2.0 over
stdin/stdout, the same transport Helix's other built-in MCP servers use):
every incoming JSON-RPC message is forwarded to the provider's Streamable HTTP
endpoint over a persistent session, and the provider's JSON-RPC responses are
relayed back. Tool surface (e.g. `web_search_exa`) is defined entirely by the
provider, so the extraction stays faithful to the plugin.

Reads configuration from environment variables:
  WEBSEARCH_PROVIDER          - primary provider: "exa" (default) or "tavily"
  WEBSEARCH_FALLBACK_PROVIDER - optional fallback provider when primary quota/rate limit is hit
  EXA_API_KEY                 - Optional Exa API key (anonymous tier works without it)
  TAVILY_API_KEY              - Required when provider/fallback is tavily
"""

import json
import os
import sys
import time
from typing import Any

import requests

# Configuration from environment
WEBSEARCH_PROVIDER_ENV = os.environ.get("WEBSEARCH_PROVIDER", "exa").lower().strip()
WEBSEARCH_FALLBACK_PROVIDER_ENV = os.environ.get("WEBSEARCH_FALLBACK_PROVIDER", "").lower().strip()
EXA_API_KEY = os.environ.get("EXA_API_KEY", "").strip()
TAVILY_API_KEY = os.environ.get("TAVILY_API_KEY", "").strip()
WEBSEARCH_LOG_FILE = os.environ.get("WEBSEARCH_LOG_FILE", "").strip() or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "websearch_mcp.log"
)

# Remote provider endpoints (identical to the plugin's remote MCP config)
REMOTE_URLS = {
    "exa": "https://mcp.exa.ai/mcp?tools=web_search_exa",
    "tavily": "https://mcp.tavily.com/mcp/",
}

HTTP_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}

# Per-request timeouts: initialize is fast, tools/call can search the web
INIT_TIMEOUT = 15
CALL_TIMEOUT = 60

_session: requests.Session | None = None
_provider_state: dict[str, dict[str, Any]] = {}


_log_file_error_reported = False


def _log(message: str) -> None:
    """Diagnostics to the log file only (never pollute the MCP stdout channel).

    stderr is deliberately NOT written here: when this proxy is spawned with
    stderr=PIPE and the parent never drains it, the ~4KB pipe buffer fills
    after a few hundred lines and every further stderr write blocks forever
    (this froze the server every ~10 min under the 10s health-check pings).
    """
    global _log_file_error_reported
    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    line = f"[{ts}] {message}"

    log_path = WEBSEARCH_LOG_FILE
    if not log_path:
        return
    try:
        log_dir = os.path.dirname(log_path)
        if log_dir:
            os.makedirs(log_dir, exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception as e:
        if not _log_file_error_reported:
            _log_file_error_reported = True
            sys.stderr.write(f"[{ts}] [websearch] failed to write log file {log_path}: {e}\n")
            sys.stderr.flush()


def _shorten(value: Any, limit: int = 400) -> str:
    try:
        text = json.dumps(value, ensure_ascii=False)
    except Exception:
        text = str(value)
    text = text.replace("\n", "\\n")
    if len(text) > limit:
        return text[:limit] + f"...(truncated,{len(text)} chars)"
    return text


def _summarize_responses(responses: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for r in responses[:3]:
        if "error" in r:
            err = r.get("error") or {}
            if isinstance(err, dict):
                parts.append(f"error={_shorten({'code': err.get('code'), 'message': err.get('message')}, 220)}")
            else:
                parts.append(f"error={_shorten(err, 220)}")
            continue
        if "result" in r:
            res = r.get("result") or {}
            if isinstance(res, dict):
                keys = list(res.keys())[:6]
                is_error = res.get("isError")
                content = res.get("content")
                content_count = len(content) if isinstance(content, list) else 0
                parts.append(f"result_keys={keys} isError={is_error!r} content_items={content_count}")
            else:
                parts.append(f"result={_shorten(res, 220)}")
            continue
        parts.append(f"keys={list(r.keys())[:6]}")
    return "; ".join(parts) if parts else "no-responses"


def _get_session() -> requests.Session:
    global _session
    if _session is None:
        _session = requests.Session()
    return _session


def _state(provider: str) -> dict[str, Any]:
    if provider not in _provider_state:
        _provider_state[provider] = {
            "session_id": None,
            "exhausted": False,
            "initialized": False,
        }
    return _provider_state[provider]


def _parse_sse(body: str) -> list[dict[str, Any]]:
    """Parse an SSE response body into JSON-RPC payloads.

    Handles both SSE framing (event: message / data: {...}) and servers that
    reply with plain JSON (Content-Type: application/json).
    """
    raw = body.strip()
    if not raw:
        return []
    if raw.startswith("{"):
        try:
            return [json.loads(raw)]
        except json.JSONDecodeError:
            try:
                return [json.loads(raw, strict=False)]
            except Exception:
                return []

    def _append_payload(payload: str, messages: list[dict[str, Any]]) -> None:
        payload = payload.strip()
        if not payload or payload == "[DONE]":
            return
        try:
            messages.append(json.loads(payload))
            return
        except Exception:
            pass
        try:
            messages.append(json.loads(payload, strict=False))
            _log(f"[websearch] parsed SSE payload with strict=False len={len(payload)}")
            return
        except Exception:
            pass
        _log(f"[websearch] skipped non-JSON SSE data: {_shorten(payload, 200)}")

    messages: list[dict[str, Any]] = []
    data_lines: list[str] = []

    for line in body.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if line.startswith("data:"):
            data_lines.append(line[len("data:"):].lstrip())
            continue

        # Blank line separates SSE events.
        if line == "":
            if data_lines:
                _append_payload("\n".join(data_lines), messages)
                data_lines = []
            continue

        # Some MCP-over-HTTP providers may emit JSON payloads containing raw
        # newlines inside string fields; SSE line-splitting then breaks the
        # JSON into continuation lines. Re-attach such continuations to the
        # current data payload instead of dropping the whole response.
        if data_lines and not line.startswith(("event:", "id:", "retry:", ":")):
            data_lines.append(line)
            continue

        # Ignore other SSE control/comment lines.

    if data_lines:  # trailing event without closing blank line
        _append_payload("\n".join(data_lines), messages)
    return messages


def _normalize_provider(name: str) -> str:
    name = (name or "").lower().strip()
    if name in REMOTE_URLS:
        return name
    if name:
        _log(f"[websearch] unknown WEBSEARCH_PROVIDER '{name}' (expected exa|tavily); defaulting to exa")
    return "exa"


def provider_name() -> str:
    """Primary provider from env."""
    return _normalize_provider(WEBSEARCH_PROVIDER_ENV)


def fallback_provider_name() -> str:
    """Optional fallback provider from env."""
    name = (WEBSEARCH_FALLBACK_PROVIDER_ENV or "").lower().strip()
    if not name:
        return ""
    name = _normalize_provider(name)
    primary = provider_name()
    if name == primary:
        return ""
    if name == "tavily" and not TAVILY_API_KEY:
        _log("[websearch] fallback provider tavily configured but TAVILY_API_KEY is missing")
    return name


def _provider_headers(provider: str) -> dict[str, str]:
    headers = dict(HTTP_HEADERS)
    sid = _state(provider).get("session_id")
    if sid:
        headers["Mcp-Session-Id"] = sid
    if provider == "exa" and EXA_API_KEY:
        headers["Authorization"] = f"Bearer {EXA_API_KEY}"
    if provider == "tavily" and TAVILY_API_KEY:
        # Tavily MCP requires auth; without it the endpoint returns 401.
        headers["Authorization"] = f"Bearer {TAVILY_API_KEY}"
    return headers


def _is_quota_error(status_code: int, responses: list[dict[str, Any]], raw_text: str = "") -> bool:
    if status_code in (402, 429):
        return True
    text_parts = [raw_text[:500].lower()]
    for r in responses:
        err = r.get("error") or {}
        if isinstance(err, dict):
            text_parts.append(str(err.get("message", "")).lower())
            text_parts.append(str(err.get("data", "")).lower())
        # Some servers return tool errors inside result content/isError
        res = r.get("result") or {}
        if isinstance(res, dict):
            if res.get("isError") is True:
                for item in (res.get("content") or []):
                    if isinstance(item, dict):
                        text_parts.append(str(item.get("text", "")).lower())
    hay = "\n".join(text_parts)
    markers = [
        "quota", "rate limit", "ratelimit", "too many requests", "limit exceeded",
        "usage limit", "monthly limit", "exceeded", "credits", "credit limit",
        "insufficient", "plan limit", "billing", "payment required",
    ]
    if status_code in (401, 403):
        # Only treat auth/forbidden as quota-exhaustion when message hints at limits.
        return any(m in hay for m in markers)
    return any(m in hay for m in markers)


def _map_tool_call_for_provider(message: dict[str, Any], provider: str) -> dict[str, Any]:
    """Map tool calls when falling back between providers with different tool names."""
    if provider != "tavily":
        return message
    params = dict(message.get("params") or {})
    name = params.get("name")
    args = dict(params.get("arguments") or {})
    if name == "web_search_exa":
        params["name"] = "tavily_search"
        # Map common Exa args to Tavily args.
        if "numResults" in args and "max_results" not in args:
            try:
                args["max_results"] = int(args.pop("numResults"))
            except Exception:
                args.pop("numResults", None)
        # Exa uses "query" same as Tavily; keep it.
        params["arguments"] = args
        mapped = dict(message)
        mapped["params"] = params
        _log("[websearch] mapped tool call web_search_exa -> tavily_search for fallback provider tavily")
        return mapped
    return message


def _forward_remote_once(message: dict[str, Any], timeout: float, provider: str) -> tuple[int, list[dict[str, Any]], str]:
    """Forward one JSON-RPC message to provider endpoint. Returns (status, responses, raw_text)."""
    url = REMOTE_URLS[provider]
    headers = _provider_headers(provider)
    method = message.get("method")
    tool_name = ""
    args_preview = ""
    if method == "tools/call":
        params = message.get("params") or {}
        tool_name = str(params.get("name") or "")
        args_preview = _shorten(params.get("arguments") or {}, 300)
        _log(
            f"[websearch] call start provider={provider} tool={tool_name} id={message.get('id')} "
            f"timeout={timeout}s args={args_preview}"
        )
    elif method == "initialize":
        _log(f"[websearch] initialize start provider={provider} endpoint={url}")
    elif method == "tools/list":
        _log(f"[websearch] tools/list start provider={provider}")

    t0 = time.time()
    resp = _get_session().post(url, json=message, headers=headers, timeout=timeout)
    elapsed_ms = int((time.time() - t0) * 1000)

    if message.get("method") == "initialize":
        sid = resp.headers.get("Mcp-Session-Id")
        if sid:
            _state(provider)["session_id"] = sid
        if resp.status_code in (200, 201, 202):
            _state(provider)["initialized"] = True

    raw_text = resp.text or ""
    if resp.status_code not in (200, 201, 202):
        _log(
            f"[websearch] http error provider={provider} method={method} tool={tool_name or '-'} "
            f"status={resp.status_code} elapsed_ms={elapsed_ms} body={_shorten(raw_text, 300)}"
        )
        return resp.status_code, [{
            "jsonrpc": "2.0",
            "id": message.get("id"),
            "error": {
                "code": -32000,
                "message": f"Provider MCP ({provider}) returned HTTP {resp.status_code}: {raw_text[:300]}",
            },
        }], raw_text

    responses = _parse_sse(raw_text)
    if method == "tools/call":
        _log(
            f"[websearch] call done provider={provider} tool={tool_name} id={message.get('id')} "
            f"status={resp.status_code} elapsed_ms={elapsed_ms} responses={len(responses)} "
            f"summary={_summarize_responses(responses)}"
        )
    elif method == "initialize":
        _log(
            f"[websearch] initialize done provider={provider} status={resp.status_code} "
            f"elapsed_ms={elapsed_ms} session={'yes' if _state(provider).get('session_id') else 'no'}"
        )
    elif method == "tools/list":
        tool_names: list[str] = []
        for r in responses:
            result = r.get("result") or {}
            if isinstance(result, dict):
                tools = result.get("tools") or []
                if isinstance(tools, list):
                    for t in tools:
                        if isinstance(t, dict) and t.get("name"):
                            tool_names.append(str(t["name"]))
        _log(
            f"[websearch] tools/list done provider={provider} status={resp.status_code} "
            f"elapsed_ms={elapsed_ms} tools={tool_names[:10]}"
        )
    return resp.status_code, responses, raw_text


def _ensure_initialized(provider: str) -> None:
    """Initialize fallback provider session lazily."""
    st = _state(provider)
    if st.get("initialized"):
        return
    init_msg = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "helix-websearch-proxy", "version": "1.0"},
        },
    }
    status, responses, raw = _forward_remote_once(init_msg, INIT_TIMEOUT, provider)
    if status in (200, 201, 202):
        st["initialized"] = True
        # Send initialized notification (best effort)
        try:
            note = {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}
            _forward_remote_once(note, INIT_TIMEOUT, provider)
        except Exception:
            pass
        _log(f"[websearch] initialized fallback provider={provider}")
    else:
        _log(f"[websearch] failed to initialize fallback provider={provider} status={status} body={raw[:200]}")


def _forward_remote(message: dict[str, Any], timeout: float) -> list[dict[str, Any]]:
    """Forward message to primary provider, falling back on quota/rate-limit errors."""
    primary = provider_name()
    fallback = fallback_provider_name()
    provider = primary

    # If primary already known exhausted, go straight to fallback for tool calls.
    if _state(primary).get("exhausted") and fallback and message.get("method") == "tools/call":
        provider = fallback
        _ensure_initialized(provider)
        message = _map_tool_call_for_provider(message, provider)

    status, responses, raw_text = _forward_remote_once(message, timeout, provider)

    # Fallback on quota exhaustion for tool calls.
    if (
        message.get("method") == "tools/call"
        and provider == primary
        and fallback
        and _is_quota_error(status, responses, raw_text)
    ):
        _state(primary)["exhausted"] = True
        _log(f"[websearch] primary provider={primary} quota/limit reached; falling back to {fallback}")
        try:
            _ensure_initialized(fallback)
            mapped = _map_tool_call_for_provider(message, fallback)
            status2, responses2, raw2 = _forward_remote_once(mapped, timeout, fallback)
            if status2 in (200, 201, 202) and not _is_quota_error(status2, responses2, raw2):
                return responses2
            # If fallback also fails, return fallback error (more actionable than primary quota error).
            return responses2
        except Exception as e:
            _log(f"[websearch] fallback provider={fallback} failed: {e}")
            return responses

    return responses


def process_message(msg: dict[str, Any]) -> list[dict[str, Any]]:
    """Process a single JSON-RPC message from stdin, returning responses to write."""
    req_id = msg.get("id")
    method = msg.get("method")

    # Answer protocol-level pings locally instead of forwarding them to the
    # remote provider: a health check must not depend on provider latency or
    # availability, and must not consume provider requests. Any JSON-RPC
    # reply proves this proxy process is alive.
    if method == "ping":
        _log(f"[websearch] recv ping id={req_id} (answered locally, not forwarded)")
        if req_id is None:
            return []
        return [{"jsonrpc": "2.0", "id": req_id, "result": {}}]

    if method == "tools/call":
        params = msg.get("params") or {}
        _log(
            f"[websearch] recv tools/call id={req_id} tool={params.get('name')} "
            f"args={_shorten(params.get('arguments') or {}, 300)}"
        )
    elif method:
        _log(f"[websearch] recv method={method} id={req_id}")

    # Use a shorter timeout for the handshake, a longer one for tool calls.
    timeout = CALL_TIMEOUT if msg.get("method") == "tools/call" else INIT_TIMEOUT

    try:
        responses = _forward_remote(msg, timeout)
    except requests.exceptions.Timeout:
        _log(f"[websearch] timeout method={method} id={req_id} timeout={timeout}s")
        return [{
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32000, "message": "Provider MCP timed out"},
        }]
    except requests.exceptions.RequestException as e:
        _log(f"[websearch] request error method={method} id={req_id} err={e}")
        return [{
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32000, "message": f"Provider MCP request failed: {e}"},
        }]

    # Relay only JSON-RPC responses (payloads carrying an id) back to the stdio
    # client; swallow server-initiated notifications (e.g. notifications/message).
    out = [r for r in responses if "id" in r]
    if method == "tools/call":
        _log(f"[websearch] reply tools/call id={req_id} responses={len(out)} summary={_summarize_responses(out)}")
    return out


def main() -> None:
    """Main loop: read JSON-RPC from stdin, write responses to stdout."""
    primary = provider_name()
    fallback = fallback_provider_name()
    if primary == "tavily" and not TAVILY_API_KEY:
        _log("[websearch] TAVILY_API_KEY is required for provider=tavily; "
             "tool calls will fail until it is set")
    if primary == "exa" and not EXA_API_KEY:
        _log("[websearch] EXA_API_KEY not set; Exa anonymous tier may be used (limited)")

    _log(f"[websearch] primary={primary} endpoint={REMOTE_URLS[primary]} fallback={fallback or '(none)'}")

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg: dict[str, Any] = {}
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            error_resp: dict[str, Any] = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "Parse error: invalid JSON"},
            }
            try:
                import re
                id_match = re.search(r'"id"\s*:\s*(\d+)', line)
                if id_match:
                    error_resp["id"] = int(id_match.group(1))
            except Exception:
                pass
            sys.stdout.write(json.dumps(error_resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue
        try:
            responses = process_message(msg)
        except Exception as e:
            responses = [{
                "jsonrpc": "2.0",
                "id": msg.get("id"),
                "error": {"code": -32603, "message": f"Internal error: {e}"},
            }]
        for resp in responses:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
