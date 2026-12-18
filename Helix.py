#!/usr/bin/env python3
"""
AI Hybrid-Driven Agent Service
Main entry point for the Flask-based AI Agent service.

Architecture:
- JSON-RPC 2.0 API on configurable RPC port (default: 11555)
- Admin web UI on configurable admin port (default: 11556)
- LangGraph-based dual-loop orchestrator
- Multi-LLM support (Ollama, OpenAI, Gemini, DeepSeek)
- Built-in tools: web_search, image_search, create_ppt, save_code, bash

Usage:
    python3 Helix.py                        # Run with default config
    python3 Helix.py --rpc-port 11555       # Custom RPC port
    python3 Helix.py --admin-port 11556     # Custom admin port
    python3 Helix.py --debug                # Debug mode
"""

import atexit
import os
import signal
import sys
import argparse
import threading
from flask import Flask

# Add project root to path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from modules.utils.logger import init_logger, log_info, log_error, log_orchestrator, log_warning
from modules.config.config_manager import ConfigManager
from modules.utils.paths import project_path
from modules.app.routes import api_bp, admin_bp, create_admin_routes
from modules.channels.thinking.webhook_routes import thinking_bp
from modules.channels.routes import imbot_bp
from HelixCore.tools.base import tool_registry
from modules.mcp.mcp_registry import registry as mcp_registry


def create_service_app() -> Flask:
    """Create the main service Flask app."""
    app = Flask(__name__)
    # 保持 dict 插入序输出 JSON（默认 sort_keys=True 会打乱 intents 等顺序，
    # 破坏 generic 固定排首位的前端展示保证）
    app.json.sort_keys = False
    app.register_blueprint(api_bp)
    app.register_blueprint(imbot_bp)
    app.register_blueprint(thinking_bp)
    return app


def create_admin_app() -> Flask:
    """Create the admin web UI Flask app."""
    app = Flask(
        __name__,
        template_folder="web/templates",
        static_folder="web/static",
        static_url_path="/static"
    )
    # 与 service app 一致：保持 dict 插入序，避免 jsonify 默认字母排序
    # 破坏 intents 等键序敏感响应的顺序保证
    app.json.sort_keys = False
    app.register_blueprint(admin_bp)
    app.register_blueprint(api_bp)
    app.register_blueprint(imbot_bp)
    app.register_blueprint(thinking_bp)
    create_admin_routes(app)

    # Add CORS headers
    @app.after_request
    def add_cors(response):
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type"
        return response

    return app


def _prepare_tiktoken_cache(config: ConfigManager) -> None:
    """Point tiktoken's encoding cache at a persistent dir and warm it at startup.

    tiktoken caches cl100k_base.tiktoken under /tmp/data-gym-cache by default;
    /tmp does not survive reboots on this host, so the first task after boot
    had to re-download the encoding file — and when the outbound network path
    was not ready yet (gateway fake-ip proxy still starting up), that download
    failure once took down an entire cron task (2026-12-18 06:30).

    ``server.tiktoken_cache_dir`` (project-relative or absolute) keeps the
    cache persistent across reboots. The warm-up — cache hit → read locally,
    miss → download — runs in a background thread so a slow or failing
    download never blocks startup; runtime token estimation degrades to
    SimpleEstimator (with a warning) until the cache is available. An empty
    value disables the feature and keeps tiktoken's /tmp default.
    """
    cache_dir = str(config.get("server.tiktoken_cache_dir", "") or "").strip()
    if not cache_dir:
        return
    if not os.path.isabs(cache_dir):
        cache_dir = project_path(cache_dir)
    os.environ["TIKTOKEN_CACHE_DIR"] = cache_dir
    try:
        os.makedirs(cache_dir, exist_ok=True)
    except OSError as exc:
        log_warning(f"tiktoken cache dir not usable ({cache_dir}): {exc}")
        return

    def _warm() -> None:
        try:
            import tiktoken
            # 缓存命中时直接读本地文件，缺失时才发起下载
            tiktoken.get_encoding("cl100k_base")
            log_info(f"tiktoken cache ready: {cache_dir}")
        except Exception as exc:
            log_warning(
                f"tiktoken cl100k_base warm-up failed "
                f"({type(exc).__name__}: {exc}); token estimation degrades "
                "to SimpleEstimator until the cache is available"
            )

    threading.Thread(target=_warm, name="tiktoken-warmup", daemon=True).start()


def main():
    parser = argparse.ArgumentParser(description="AI Hybrid Agent Service")
    parser.add_argument("--rpc-port", type=int, default=None, help="JSON-RPC 2.0 API port (default: 11555, endpoint: POST /api/rpc)")
    parser.add_argument("--admin-port", type=int, default=None, help="Admin web UI port (default: 11556)")
    parser.add_argument("--host", type=str, default=None, help="Bind address")
    parser.add_argument("--debug", action="store_true", default=None, help="Debug mode")
    args = parser.parse_args()

    # Initialize config
    config = ConfigManager()

    # Override with CLI args
    rpc_port = args.rpc_port or config.get_rpc_port()
    admin_port = args.admin_port or config.get_admin_port()
    host = args.host or config.get_host()
    debug = args.debug if args.debug is not None else config.is_debug()

    # Initialize logger
    init_logger(config.get("server.log_file", "debugout.log"), console=debug)

    # tiktoken 编码缓存：持久目录 + 启动预热（详见函数 docstring）
    _prepare_tiktoken_cache(config)

    # Suppress Flask/werkzeug access logs (GET / 200, etc.)
    import logging
    logging.getLogger("werkzeug").setLevel(logging.WARNING)

    log_info(f"Starting AI Hybrid Agent Service...")
    log_info(f"RPC port: {rpc_port}, Admin port: {admin_port}, Host: {host}, Debug: {debug}")

    # ═══ 组合根：装配共享工具池，再为每个通道构建私有运行时 ═══
    from modules.app.routes import configure as configure_routes
    from modules.channels.manager import ChannelManager
    from modules.channels.routes import configure as configure_channel_routes
    from modules.channels.runtime import build_channel_runtime
    from modules.channels.web.channel import WebChannel
    from modules.channels.wechat.authenticator import WeChatAuthenticator
    from modules.channels.wechat.channel import WeChatChannel
    from modules.channels.wechat.ilink_client import ILinkBotsClient

    # ① Host 驱动共享工具池：扫描插件目录 + 读取运行时配置 Helix.run.json + 装载 MCP。
    #    （首次启动时 Helix.run.json 不存在则从模板 Helix.json 复制生成）
    #    该池仅作为通用工具来源；各通道私有 registry 在装配时从此复制，
    #    并追加本通道专属的 ask_user / get_context / clear_context 实例。
    from modules.host.plugin_loader import discover_plugins, load_tool_config
    discover_plugins(tool_registry)
    load_tool_config(tool_registry)
    log_info(f"Plugin tools registered: {len(tool_registry.get_all())} tool(s)")

    mcp_registry.initialize()
    from plugins.mcp_tools import register_mcp_tools
    register_mcp_tools(tool_registry)
    log_info(f"All tools registered: {len(tool_registry.get_all())} tool(s)")

    mcp_registry.initialize()
    from plugins.mcp_tools import register_mcp_tools
    register_mcp_tools(tool_registry)
    log_info(f"All tools registered: {len(tool_registry.get_all())} tool(s)")

    # ═══ 进程退出时回收 MCP 子进程 ═══
    # Helix 退出（正常返回 / 异常 / SIGINT / SIGTERM）时终止 spawn 的子进程
    # （内置 HTTP 服务器如 weather_mcp）并断开全部 MCP 客户端（含 stdio 子进程），
    # 避免子进程残留为孤儿继续占用端口。SIGKILL 场景由子进程侧 PR_SET_PDEATHSIG 兜底。
    def _shutdown_mcp_registry() -> None:
        try:
            mcp_registry.shutdown()
        except Exception as e:
            log_error(f"MCP Registry shutdown on exit failed: {e}")

    atexit.register(_shutdown_mcp_registry)

    def _handle_exit_signal(signum: int, frame) -> None:
        log_info(f"Received signal {signum}, shutting down MCP servers...")
        sys.exit(0)

    signal.signal(signal.SIGTERM, _handle_exit_signal)
    signal.signal(signal.SIGINT, _handle_exit_signal)

    # ② 构造并注册通道（Web 快速测试 + 微信）
    web_channel = WebChannel()

    imbot_config = config.get("imbot", {})
    poll_timeout = imbot_config.get("poll_timeout", 50)
    proxy = imbot_config.get("proxy", "") or config.get("server.proxy", "")
    ilink_client = ILinkBotsClient(proxy=proxy or None)
    wechat_auth = WeChatAuthenticator(client=ilink_client)
    wechat_channel = WeChatChannel(
        client=ilink_client,
        authenticator=wechat_auth,
        poll_timeout=poll_timeout,
    )

    channel_manager = ChannelManager()
    channel_manager.register(web_channel)
    channel_manager.register(wechat_channel)

    # ②'' 输出通道注册表（通用跨通道推送）：wechat 通道即 iLinkBot 输出，
    #     任意通道可在此 register 为 sink，供 cron 等消费者跨通道推送
    from modules.channels.dispatcher import get_dispatcher
    get_dispatcher().register("ilinkbot", wechat_channel, label="微信")

    # ②' 定时任务通道：Helix 启动即拉起调度器线程（区别于系统 crond，
    #    由 Helix 后端自维护）。不注册 ask_user 三件套 —— 定时任务为
    #    一次性自动执行，无提问、无上下文关联
    from modules.channels.cron.channel import CronChannel

    cron_channel = CronChannel()
    channel_manager.register(cron_channel)

    # ②'''''' 思考通道：外部事件（RSS 订阅 / WebHook 推送）固定以 Thinking
    #       意图交给智能体处理，结果落 db/thinking.db。不注册 ask_user
    #       三件套 —— 自动处理无提问、无上下文关联（同 cron 通道）
    from modules.channels.thinking.channel import ThinkingChannel
    from modules.channels.thinking.sources import (
        get_rss_source,
        get_webhook_source,
    )

    thinking_channel = ThinkingChannel()
    channel_manager.register(thinking_channel)

    # ②''' 外部事件输入总线装配：事件源（定时器线程/微信轮询线程）→ EventBus
    #      → EventBroker 按 event_type 路由到 Channel 处理器。消息类型与
    #      Channel 类型解耦 —— 未来新增消息源或切换处理方（如 Thinking
    #      Channel）只改此处注册，生产端零改动
    from modules.events import get_event_broker, get_event_bus, get_source_registry

    event_broker = get_event_broker()
    event_broker.register("cron.timer", cron_channel)
    event_broker.register("wechat.message", wechat_channel)
    event_broker.register("rss.feed", thinking_channel)
    event_broker.register("webhook.push", thinking_channel)
    get_event_bus().subscribe(event_broker)
    atexit.register(get_event_bus().stop)

    # ②'''' 事件源注册表装配：统一登记全部感知端（cron 调度器 / 微信轮询源），
    #        Helix 退出时经 stop_all 统一回收感知线程。atexit 后注册先执行（LIFO）：
    #        stop_all 先于 bus.stop —— 先停生产者、再停总线消费者
    from modules.channels.cron.scheduler import get_scheduler

    source_registry = get_source_registry()
    source_registry.register(get_scheduler())
    wechat_channel.attach_source(wechat_channel._source)
    source_registry.register(wechat_channel._source)
    cron_channel.attach_source(get_scheduler())
    rss_source = get_rss_source()
    webhook_source = get_webhook_source()
    thinking_channel.attach_source(rss_source)
    thinking_channel.attach_source(webhook_source)
    source_registry.register(rss_source)
    source_registry.register(webhook_source)
    atexit.register(source_registry.stop_all)

    # ③ 每通道装配私有运行时（独立 LLM 后端/日志、事件出口、broker、
    #    工具表与编排器）；须在共享工具池就绪后执行，私有 registry
    #    才能复制到完整工具集
    for ch in (web_channel, wechat_channel):
        build_channel_runtime(ch)
    build_channel_runtime(cron_channel, include_channel_tools=False)
    build_channel_runtime(thinking_channel, include_channel_tools=False)

    wechat_channel.restore_session()

    # 启动定时任务调度（start 幂等：已 started 直接返回；先幂等迁移
    # cron.json 补齐 output_channels 字段，原字段值原样保留）
    from modules.channels.cron import store as cron_store
    cron_store.ensure_schema()
    cron_channel.start()
    thinking_channel.start()

    # ④ 注入 routes：RPC agent/* 与用户应答/取消经 ChannelManager 落到对应通道，
    #    imbot/* 管理接口同样经 ChannelManager 分发
    configure_routes(channel_manager)
    configure_channel_routes(channel_manager)

    # Create apps
    service_app = create_service_app()
    admin_app = create_admin_app()

    # Add CORS to service app too
    @service_app.after_request
    def add_cors_svc(response):
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type"
        return response

    # Run admin app in a separate thread
    def run_admin():
        log_info(f"Admin UI starting on http://{host}:{admin_port}")
        admin_app.run(host=host, port=admin_port, debug=False, use_reloader=False)

    admin_thread = threading.Thread(target=run_admin, daemon=True)
    admin_thread.start()

    # Run service app in main thread
    log_info(f"JSON-RPC API starting on http://{host}:{rpc_port}")
    log_orchestrator("System ready. Waiting for requests...")
    log_orchestrator(f"Admin panel: http://{host}:{admin_port}")
    log_orchestrator(f"RPC endpoint: POST http://{host}:{rpc_port}/api/rpc")

    try:
        service_app.run(host=host, port=rpc_port, debug=False, use_reloader=False)
    except KeyboardInterrupt:
        log_info("Shutting down...")
    except Exception as e:
        log_error(f"Fatal error: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
