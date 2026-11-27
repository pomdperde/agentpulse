"""进程内系统资源采集：CPU / 内存 / 磁盘 / 网络。

设计：
- 后台 asyncio 任务周期性采样，阻塞的 psutil 调用放线程池，不卡事件循环
- 样本写入 metrics_samples（环形缓冲，超保留期自动清理）
- 阈值超限时写 alert_events，恢复时自动标记 resolved；同一告警未恢复前不重复插入
- 所有异常内部吞掉，采集故障不影响主服务
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime
from pathlib import Path

import psutil

from agentpulse.infra import alert_notify, db


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


# 百分比类指标阈值：(warn, critical)
_THRESHOLDS: dict[str, tuple[float, float]] = {
    "cpu_percent": (80.0, 90.0),
    "mem_percent": (80.0, 90.0),
    "disk_percent": (85.0, 92.0),
}

# 指标名 -> 告警名
_ALERT_NAME = {
    "cpu_percent": "cpu_high",
    "mem_percent": "mem_high",
    "disk_percent": "disk_high",
}


class SystemMetricsCollector:
    def __init__(
        self,
        interval: float = 30.0,
        disk_path: Path | str | None = None,
        retention_days: int = 7,
    ) -> None:
        self.interval = max(5.0, float(interval))
        self.disk_path = str(disk_path) if disk_path else str(Path.cwd())
        self.retention_days = max(1, int(retention_days))
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        # (bytes_recv, bytes_sent, monotonic)，用于算网络速率
        self._prev_net: tuple[int, int, float] | None = None
        # 内存中跟踪未恢复的 (source, name)，避免每轮查库
        self._open: set[tuple[str, str]] = set()

    async def start(self) -> None:
        # 加载已有的未恢复告警，避免进程重启后重复开告警
        try:
            self._open = await db.open_alert_keys()
        except Exception:
            self._open = set()
        # 初始化 cpu_percent 基线（interval=None 非阻塞，首次返回 0 但会记录起始点）
        try:
            psutil.cpu_percent(interval=None)
        except Exception:
            pass
        self._stop.clear()
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None and not self._task.done():
            try:
                await asyncio.wait_for(self._task, timeout=5.0)
            except asyncio.TimeoutError:
                self._task.cancel()

    def _collect(self) -> list[tuple]:
        """阻塞采集，返回 [(ts, category, name, value, labels_json), ...]"""
        ts = _now_iso()
        rows: list[tuple] = []

        cpu = float(psutil.cpu_percent(interval=None))
        rows.append((ts, "system", "cpu_percent", round(cpu, 2), ""))

        vm = psutil.virtual_memory()
        rows.append((ts, "system", "mem_percent", round(float(vm.percent), 2), ""))
        rows.append((ts, "system", "mem_used_mb", round(vm.used / 1024 / 1024, 1), ""))
        rows.append((ts, "system", "mem_total_mb", round(vm.total / 1024 / 1024, 1), ""))

        try:
            du = psutil.disk_usage(self.disk_path)
            rows.append((ts, "system", "disk_percent", round(float(du.percent), 2), ""))
            rows.append((ts, "system", "disk_used_gb", round(du.used / 1024**3, 2), ""))
            rows.append((ts, "system", "disk_total_gb", round(du.total / 1024**3, 2), ""))
        except Exception:
            pass

        try:
            io = psutil.net_io_counters()
            now_m = time.monotonic()
            if self._prev_net is not None:
                prev_recv, prev_sent, prev_t = self._prev_net
                dt = max(1e-3, now_m - prev_t)
                recv_rate = (io.bytes_recv - prev_recv) / dt  # bytes/s
                sent_rate = (io.bytes_sent - prev_sent) / dt
                rows.append((ts, "system", "net_recv_mbps", round(recv_rate * 8 / 1e6, 3), ""))
                rows.append((ts, "system", "net_sent_mbps", round(sent_rate * 8 / 1e6, 3), ""))
            self._prev_net = (io.bytes_recv, io.bytes_sent, now_m)
        except Exception:
            pass

        return rows

    async def _evaluate_alerts(self, samples: list[tuple]) -> None:
        for _ts, _category, name, value, _labels in samples:
            if name not in _THRESHOLDS:
                continue
            warn, crit = _THRESHOLDS[name]
            key = ("system", _ALERT_NAME[name])
            if value >= crit:
                level = "critical"
                threshold = crit
            elif value >= warn:
                level = "warn"
                threshold = warn
            else:
                if key in self._open:
                    if await db.resolve_alert(*key):
                        self._open.discard(key)
                continue
            if key not in self._open:
                msg = f"{name} 达到 {value}%，超过 {level} 阈值 {threshold}%"
                if await db.insert_alert(level, key[0], key[1], msg, float(value)):
                    self._open.add(key)
                    await self._notify(level, key, msg, value)

    async def _notify(
        self, level: str, key: tuple[str, str], message: str, value: float
    ) -> None:
        """告警外发失败只吞掉异常，不能中断采集循环。"""
        try:
            await alert_notify.notify_alert(
                {
                    "level": level,
                    "source": key[0],
                    "name": key[1],
                    "message": message,
                    "value": value,
                    "ts": _now_iso(),
                }
            )
        except Exception:
            pass

    async def _run(self) -> None:
        while not self._stop.is_set():
            try:
                samples = await asyncio.to_thread(self._collect)
                if samples:
                    await db.insert_metric_samples(samples)
                    await self._evaluate_alerts(samples)
                await db.sweep_old_metrics(self.retention_days)
            except Exception:
                pass
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval)
            except asyncio.TimeoutError:
                pass
