#!/usr/bin/env python3
"""
Built-in SearXNG MCP Server (stdio transport).

Provides web_search tool via MCP protocol.
Reads configuration from environment variables:
  SEARXNG_BASE_URL  - SearXNG instance URL (default: http://localhost:8888)
  SEARXNG_MAX_RESULTS - Max results per query (default: 10)

Implements MCP stdio transport (JSON-RPC 2.0 over stdin/stdout).
"""

import json
import os
import sys
from typing import Any

import requests

# Configuration from environment
SEARXNG_BASE_URL = os.environ.get("SEARXNG_BASE_URL", "http://localhost:8888").rstrip("/")
SEARXNG_MAX_RESULTS = int(os.environ.get("SEARXNG_MAX_RESULTS", "10"))
# Language follows service setting (ConfigManager server.language) when injected;
# falls back to zh-CN for backward compatibility.
SEARXNG_LANGUAGE = os.environ.get("SEARXNG_LANGUAGE") or os.environ.get("HELIX_LANGUAGE") or "zh-CN"

# MCP Protocol version
MCP_VERSION = "2024-11-05"


def handle_initialize(req_id: int) -> dict[str, Any]:
    """Handle initialize request."""
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {
            "protocolVersion": MCP_VERSION,
            "capabilities": {
                "tools": {}
            },
            "serverInfo": {
                "name": "helix-searxng",
                "version": "1.0.0"
            }
        }
    }


def handle_list_tools(req_id: int) -> dict[str, Any]:
    """Handle tools/list request."""
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {
            "tools": [
                {
                    "name": "web_search",
                    "description": (
                        "Search the web using SearXNG. Returns a list of search results with titles, URLs, content snippets, "
                        "publishedDate and source engine. "
                        "For news/current events/hot topics/daily briefings: set categories='news' AND time_range='day' (or 'week'); "
                        "use short topic keywords (do NOT stuff a specific calendar date like 2026-12-16 into the query, and do NOT over-pack many keywords). "
                        "Use categories='general' for normal webpages/docs/official sites/quote pages. "
                        "For international news prefer an English query with language='en'; for domestic Chinese news use language='zh-CN'."
                    ),
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "query": {
                                "type": "string",
                                "description": "Search query (short, focused keywords). Avoid embedding a literal calendar date; use time_range for recency."
                            },
                            "max_results": {
                                "type": "integer",
                                "description": "Maximum number of results (default: 10)",
                                "default": 10
                            },
                            "categories": {
                                "type": "string",
                                "description": "SearXNG category. 'news' for news/current affairs; 'general' for regular web pages. Default: general.",
                                "default": "general"
                            },
                            "time_range": {
                                "type": "string",
                                "description": "Recency filter: 'day', 'week', 'month', 'year'. Strongly recommended for news (e.g. 'day'). Omit for no filter.",
                                "enum": ["day", "week", "month", "year"]
                            },
                            "language": {
                                "type": "string",
                                "description": "Search language code (e.g. 'zh-CN', 'en', 'auto'). Default: server language/env."
                            }
                        },
                        "required": ["query"]
                    }
                }
            ]
        }
    }


def handle_call_tool(req_id: int, params: dict[str, Any]) -> dict[str, Any]:
    """Handle tools/call request."""
    name = params.get("name", "")
    arguments = params.get("arguments", {})

    if name == "web_search":
        query = arguments.get("query", "")
        max_results = arguments.get("max_results", SEARXNG_MAX_RESULTS)
        categories = arguments.get("categories", "general")
        time_range = arguments.get("time_range")
        language = arguments.get("language")
        try:
            results = _search_searxng(
                query, max_results, categories=categories,
                time_range=time_range, language=language,
            )
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(results, ensure_ascii=False, indent=2)
                        }
                    ]
                }
            }
        except Exception as e:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {
                    "code": -32000,
                    "message": str(e)
                }
            }
    else:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {
                "code": -32601,
                "message": f"Tool not found: {name}"
            }
        }


def _search_searxng(query: str, max_results: int, categories: str = "general",
                      time_range: str | None = None, language: str | None = None) -> list[dict[str, str]]:
    """Execute search via SearXNG API."""
    categories = str(categories or "general").strip() or "general"
    lang = str(language or SEARXNG_LANGUAGE).strip() or SEARXNG_LANGUAGE
    # SearXNG accepts day/month/year; also tolerate "week" -> "week" (supported by many instances).
    valid_time_ranges = {"day", "week", "month", "year"}
    tr = str(time_range).strip().lower() if time_range else ""
    payload: dict[str, Any] = {
        "q": query,
        "format": "json",
        "language": lang,
        "categories": categories,
        "pageno": 1,
    }
    if tr in valid_time_ranges:
        payload["time_range"] = tr
    try:
        resp = requests.post(
            f"{SEARXNG_BASE_URL}/search",
            data=payload,
            timeout=15,
            headers={"Accept": "application/json"}
        )
        if resp.status_code == 200:
            data = resp.json()
            results = []
            for item in data.get("results", [])[:max_results]:
                entry: dict[str, str] = {
                    "title": item.get("title", ""),
                    "url": item.get("url", ""),
                    "content": item.get("content", ""),
                }
                # Surface recency/source metadata so the agent can judge freshness/relevance.
                pub = item.get("publishedDate") or item.get("pubdate") or ""
                if pub:
                    entry["publishedDate"] = str(pub)
                engine = item.get("engine") or ""
                if engine:
                    entry["engine"] = str(engine)
                source = item.get("source") or ""
                if source:
                    entry["source"] = str(source)
                results.append(entry)
            return results
        else:
            return [{
                "title": f"Search error: HTTP {resp.status_code}",
                "url": "",
                "content": f"SearXNG returned status {resp.status_code}"
            }]
    except requests.exceptions.ConnectionError:
        return [{
            "title": "Connection Error",
            "url": "",
            "content": f"Could not connect to SearXNG at {SEARXNG_BASE_URL}"
        }]
    except Exception as e:
        return [{
            "title": "Search Error",
            "url": "",
            "content": str(e)
        }]


def handle_ping(req_id: int) -> dict[str, Any]:
    """Handle ping request."""
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {}
    }


def process_message(msg: dict[str, Any]) -> list[dict[str, Any]]:
    """Process a single JSON-RPC message, returning response(s)."""
    method = msg.get("method", "")
    req_id = msg.get("id")
    params = msg.get("params", {})

    # Notifications (no id) get no response
    if req_id is None:
        return []

    if method == "initialize":
        return [handle_initialize(req_id)]
    elif method == "tools/list":
        return [handle_list_tools(req_id)]
    elif method == "tools/call":
        return [handle_call_tool(req_id, params)]
    elif method == "ping":
        return [handle_ping(req_id)]
    else:
        return [{
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {
                "code": -32601,
                "message": f"Method not found: {method}"
            }
        }]


def main():
    """Main loop: read JSON-RPC from stdin, write responses to stdout."""
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
            responses = process_message(msg)
            for resp in responses:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()
        except json.JSONDecodeError:
            error_resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {
                    "code": -32700,
                    "message": "Parse error: invalid JSON"
                }
            }
            # If we can identify an id, use it
            try:
                import re
                id_match = re.search(r'"id"\s*:\s*(\d+)', line)
                if id_match:
                    error_resp["id"] = int(id_match.group(1))
            except Exception:
                pass
            sys.stdout.write(json.dumps(error_resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
        except Exception as e:
            error_resp = {
                "jsonrpc": "2.0",
                "id": msg.get("id") if isinstance(msg, dict) else None,
                "error": {
                    "code": -32603,
                    "message": f"Internal error: {e}"
                }
            }
            sys.stdout.write(json.dumps(error_resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
