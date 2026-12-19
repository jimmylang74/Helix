"""
CronChannel — Helix 定时任务通道。

区别于 IM 通道：无外部消息接入，仅承载调度器生命周期与定时任务执行逻辑。
装配要点：

- start(): 启动 CronScheduler 线程（组合根在 Helix 启动后调用，
           满足"Helix 启动即拉起定时任务"）。调度器是纯事件生产者：
           到期任务封装为 TimerEvent 投递 EventBus，经 EventBroker 路由
           回本通道 handle_event() 执行 —— 触发与执行解耦
- handle_event(TimerEvent): EventBroker 分发落点 —— 将到期任务入队，
          由固定数量的 worker 按全局并发上限串行/限并发执行
          （system→子进程 / agent→本通道私有编排器），结果落 db/cron.db
          并按 output_channels 推送。支持同任务防重入与队列化，避免重叠。
- stop()/is_running: 透传调度器状态，使 ChannelManager.stop_all 生效
- send():  无推送出口 —— 任务结果统一落 db/cron.db，前端定时任务页查看
- ask_user/get_context/clear_context: 本通道装配时不注册三件套工具
  （build_channel_runtime(include_channel_tools=False)），这些落点
  正常情况下不会被触达；保留兜底返回提示文本。
"""

import queue
import subprocess
import threading
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from modules.channels.base import ChannelAdapter, ChannelMessage, ChannelStatus
from modules.channels.cron import store
from modules.channels.cron.scheduler import get_scheduler
from modules.config.config_manager import ConfigManager
from modules.events.base import EventBase
from modules.host.helix_profile import build_injections
from modules.utils.logger import log_debug, log_error, log_info, log_tool_call, log_warning


# 定时任务专属执行预算：只作用于 cron agent 任务，避免全局提示词改动影响其他通道。
_CRON_AGENT_BUDGET_PREFIX = (
    "[定时任务执行预算] 总节点≤3；每个采集节点最多核实3条关键事实；"
    "response≤1000字且≤10条要点，每条写「事实+日期+来源」；"
    "节点执行响应必须同时携带 node_complete/tools/need_update_node/task_graph_nodes 控制字段；"
    "信息足够即收尾，禁止以“再核实一轮”为由继续调用工具。\n"
)


def format_result_message(record: Dict[str, Any], max_output: int = 5000) -> str:
    """把一条 cron 运行结果格式化为适合 IM 推送的纯文本消息。"""
    status = "成功" if record["status"] == "success" else "失败"
    lines = [
        "【定时任务执行结果】",
        f"任务: {record['title']}",
        f"任务ID: {record['cron_id']}",
        f"类型: {record['task_type']}",
        f"状态: {status}",
        f"开始: {record['started_at']}",
        f"结束: {record['finished_at']}",
        f"耗时: {record['duration_ms']} ms",
    ]
    output = (record.get("output") or "").strip()
    if output:
        if len(output) > max_output:
            output = output[:max_output] + "\n…（输出过长，已截断）"
        lines.append("─────────────────")
        lines.append(output)
    error = (record.get("error") or "").strip()
    if error:
        lines.append("─────────────────")
        lines.append(f"[错误] {error}")
    return "\n".join(lines)


class CronChannel(ChannelAdapter):
    """定时任务通道 — 调度线程 + 私有 agent 运行时（agent 类任务用）。"""

    CHANNEL_TYPE = "cron"

    def __init__(self) -> None:
        super().__init__()
        self._queue: "queue.Queue[Optional[Dict[str, Any]]]" = queue.Queue()
        self._workers: List[threading.Thread] = []
        self._worker_lock = threading.Lock()
        self._running_lock = threading.Lock()
        self._running_ids: set[str] = set()
        self._workers_stop = threading.Event()

    # ── Lifecycle ──────────────────────────────────────────────────────

    @property
    def channel_type(self) -> str:
        return self.CHANNEL_TYPE

    @property
    def is_running(self) -> bool:
        """跟随调度器状态（started 即 running）。"""
        return get_scheduler().is_started

    def _max_concurrent_runs(self) -> int:
        """全局并发上限（默认 1：串行，避免 agent 任务重叠争抢 LLM/MCP）。"""
        try:
            value = int(ConfigManager().get("cron.max_concurrent_runs", 1))
        except Exception:
            value = 1
        return max(1, value)

    def _max_task_duration(self) -> Optional[int]:
        """单任务最大执行时长（秒）。0/None 表示无限制；默认 1800（30 分钟）。

        兼容旧配置键 cron.agent_timeout / cron.system_timeout（若新键未配置）。
        """
        cfg = ConfigManager()
        raw = cfg.get("cron.max_task_duration", None)
        if raw is None:
            # backward compat: prefer agent_timeout if present, else system_timeout
            legacy = cfg.get("cron.agent_timeout", None)
            if legacy is None:
                legacy = cfg.get("cron.system_timeout", None)
            raw = legacy if legacy is not None else 1800
        try:
            seconds = int(raw)
        except Exception:
            seconds = 1800
        if seconds <= 0:
            return None
        return max(60, seconds)

    def _ensure_workers(self) -> None:
        desired = self._max_concurrent_runs()
        with self._worker_lock:
            # 清理已退出 worker（便于配置调整后补齐）
            self._workers = [w for w in self._workers if w.is_alive()]
            for i in range(len(self._workers), desired):
                worker = threading.Thread(
                    target=self._worker_loop,
                    args=(i,),
                    daemon=True,
                    name=f"cron-worker-{i}",
                )
                self._workers.append(worker)
                worker.start()
            if self._workers:
                log_info(f"[cron] Worker pool ready (workers={len(self._workers)}, max_concurrent={desired})")

    def start(self) -> None:
        """启动调度线程与执行 worker（幂等；重复调用等价于 no-op）。"""
        self._workers_stop.clear()
        self._ensure_workers()
        get_scheduler().start()

    def stop(self) -> None:
        """停止调度线程并停止 worker（幂等）。不强杀正在执行的任务。"""
        get_scheduler().stop()
        self._workers_stop.set()
        with self._worker_lock:
            workers = list(self._workers)
        # 放入哨兵唤醒阻塞在队列上的 worker
        for _ in workers:
            try:
                self._queue.put_nowait(None)
            except Exception:
                pass
        for worker in workers:
            if worker.is_alive():
                worker.join(timeout=2)
        with self._worker_lock:
            self._workers = [w for w in self._workers if w.is_alive()]

    def restore_session(self) -> bool:
        """无持久会话；实际启动由组合根显式调用 start() 完成。"""
        return True

    # ── Messaging ──────────────────────────────────────────────────────

    def send(self, content: str, msg_type: str = "text", **kwargs) -> Dict[str, Any]:
        """无独立推送出口 — 任务结果经 store.save_result 落 db/cron.db。"""
        return {"channel": self.CHANNEL_TYPE, "delivered": False}

    def get_messages(self, limit: int = 50) -> List[ChannelMessage]:
        return []

    def get_status(self) -> ChannelStatus:
        scheduler = get_scheduler()
        status = scheduler.get_status()
        return ChannelStatus(
            channel_type=self.CHANNEL_TYPE,
            is_running=status["status"] == "started",
            is_authenticated=True,
            display_name="定时任务",
            error=status.get("error") or None,
            extra={
                "scheduler": status["status"],
                "task_count": status["task_count"],
                "enabled_count": status["enabled_count"],
                "next_run": status["next_run"] or "",
            },
        )

    # ── 通道工具落点（本通道不注册三件套工具，以下仅为兜底）────────────

    def ask_user(self, request_id: str, question: str) -> str:
        log_debug("[cron] ask_user 被调用 — 定时任务通道不支持向用户提问")
        return "错误: 定时任务为一次性自动执行任务，无法向用户提问，请基于已有信息继续"

    def get_context(self) -> str:
        log_debug("[cron] get_context 被调用 — 定时任务通道无会话上下文")
        return "定时任务为一次性任务，没有历史上下文"

    def clear_context(self) -> str:
        log_debug("[cron] clear_context 被调用 — 定时任务通道无会话可清除")
        return "定时任务为一次性任务，无需清除上下文"

    # ── 外部事件处理器（EventBroker 路由落点）─────────────────────────

    def handle_event(self, event: EventBase) -> None:
        """EventBroker 分发入口：将 TimerEvent 对应任务入队，由 worker 池执行。"""
        task = event.get("task") or {}
        if not task:
            log_error("[cron] TimerEvent 缺少 task — 丢弃")
            return
        task_id = str(task.get("id") or "")
        # 同任务防重入：已在执行中则跳过（避免慢任务重叠）
        if task_id:
            with self._running_lock:
                if task_id in self._running_ids:
                    log_warning(
                        f"[cron] Skip '{task.get('title', task_id)}' ({task_id}) — previous run still in progress"
                    )
                    return
        self._ensure_workers()
        self._queue.put(task)
        log_info(
            f"[cron] Queued '{task.get('title', task_id)}' ({task_id}, queue_size={self._queue.qsize()})"
        )

    def _worker_loop(self, worker_index: int) -> None:
        while not self._workers_stop.is_set():
            try:
                task = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if task is None:
                # 哨兵：用于 stop() 唤醒；若未 stop 则忽略
                if self._workers_stop.is_set():
                    break
                continue
            task_id = str(task.get("id") or "")
            claimed = False
            if task_id:
                with self._running_lock:
                    if task_id in self._running_ids:
                        log_warning(
                            f"[cron] Skip '{task.get('title', task_id)}' ({task_id}) in worker — already running"
                        )
                        self._queue.task_done()
                        continue
                    self._running_ids.add(task_id)
                    claimed = True
            try:
                log_info(
                    f"[cron] Worker-{worker_index} executing '{task.get('title', task_id)}' ({task_id})"
                )
                self._run_task(task)
            except Exception as e:
                log_error(f"[cron] Worker-{worker_index} task {task_id} unexpected error: {e}")
            finally:
                if claimed:
                    with self._running_lock:
                        self._running_ids.discard(task_id)
                try:
                    self._queue.task_done()
                except Exception:
                    pass

    # ── 任务执行（由调度器触发事件迁移至此）───────────────────────────

    def _run_task(self, task: Dict[str, Any]) -> None:
        """worker：执行单个任务并把结果写入 db/cron.db。"""
        started_at = datetime.now()
        status, output, error = "success", "", ""
        try:
            if task["task_type"] == "system":
                status, output, error = self._run_system(task)
            else:
                status, output, error = self._run_agent(task)
        except Exception as e:  # 兜底：任何异常都落一条 failed 记录
            status, error = "failed", f"{type(e).__name__}: {e}"
            log_error(f"[cron] Task {task['id']} crashed: {e}")
        finished_at = datetime.now()
        duration_ms = int((finished_at - started_at).total_seconds() * 1000)
        record = store.save_result(
            cron_id=task["id"],
            title=task["title"],
            task_type=task["task_type"],
            status=status,
            started_at=started_at.strftime("%Y-%m-%d %H:%M:%S"),
            finished_at=finished_at.strftime("%Y-%m-%d %H:%M:%S"),
            duration_ms=duration_ms,
            output=output,
            error=error,
        )
        log_tool_call(
            f"[cron] {task['id']} '{task['title']}' → {status} "
            f"({duration_ms}ms, result={record['result_id']})"
        )

        if task.get("repeat") == "once":
            store.disable_task(task["id"])
            log_info(f"[cron] One-shot task {task['id']} disabled after completion")

        # 输出通道推送（尽力而为，失败仅记日志，不影响结果落库）
        channels = task.get("output_channels") or []
        if channels:
            from modules.channels.dispatcher import get_dispatcher

            message = format_result_message(record)
            for ch in channels:
                outcome = get_dispatcher().send(ch, message)
                if outcome.get("ok"):
                    log_info(
                        f"[cron] Result pushed to output channel "
                        f"'{ch}' ({record['result_id']})"
                    )
                else:
                    log_warning(
                        f"[cron] Push to output channel '{ch}' failed "
                        f"for {record['result_id']}: {outcome.get('error')}"
                    )

    def _run_system(self, task: Dict[str, Any]):
        """system 任务：子进程执行 shell 命令，超时由 cron.max_task_duration 控制。"""
        timeout = self._max_task_duration()
        from modules.utils.paths import PROJECT_ROOT

        try:
            proc = subprocess.run(
                task["description"],
                shell=True,
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=PROJECT_ROOT,
            )
            output = (proc.stdout or "").strip()
            stderr = (proc.stderr or "").strip()
            if proc.returncode == 0:
                return "success", output or "(无输出)", ""
            detail = f"exit code {proc.returncode}"
            if stderr:
                detail += f": {stderr[:2000]}"
            return "failed", output, detail
        except subprocess.TimeoutExpired:
            return "failed", "", f"命令超时（>{timeout}s，最大任务时长限制）"

    def _run_agent(self, task: Dict[str, Any]):
        """agent 任务：把任务描述交给本通道私有 orchestrator 执行（带超时保护）。"""
        runtime = self.runtime
        if runtime is None or runtime.orchestrator is None:
            return "failed", "", "Cron 通道运行时尚未装配，无法执行 agent 任务"
        timeout = self._max_task_duration()

        request_id = f"req_{uuid.uuid4().hex[:12]}"
        result_box: Dict[str, Any] = {}
        error_box: Dict[str, str] = {}
        description = _CRON_AGENT_BUDGET_PREFIX + task["description"]

        def _worker():
            try:
                result_box["result"] = runtime.orchestrator.process_request(
                    description, request_id, context_injections=build_injections()
                )
            except Exception as e:
                error_box["error"] = f"{type(e).__name__}: {e}"

        t = threading.Thread(target=_worker, daemon=True, name=f"cron-agent-{task.get('id','task')}")
        t.start()
        t.join(timeout=timeout)
        if t.is_alive():
            return "failed", "", f"agent 任务超时（>{timeout}s，最大任务时长限制），已停止等待（后台线程可能仍在收尾）"

        if "error" in error_box:
            return "failed", "", error_box["error"]

        result = result_box.get("result") or {}
        final = (result.get("final_result") or "").strip()
        err = result.get("error")
        if err:
            return "failed", final, str(err)
        return "success", final or "(无输出)", ""
