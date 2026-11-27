"""Sealos 集群层指标：通过 Pod 内 ServiceAccount 调 K8s API 取 Pod 状态与资源用量。

降级策略（任何一种都不影响应用层指标）：
- 不在集群内（无 token 文件）→ available=False, reason="not_in_cluster"
- 无 RBAC 权限（403）→ available=False, reason="forbidden"
- 未装 metrics-server（404）→ 用量不可用，但 Pod 状态仍返回
- 其它异常 → reason 记录错误类型，pods 为空或部分可用
"""

from __future__ import annotations

from pathlib import Path

import httpx

_SA_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")
_API = "https://kubernetes.default.svc"
_TIMEOUT = 5.0


def _in_cluster() -> bool:
    return (_SA_DIR / "token").exists()


def _parse_cpu(value: str) -> float:
    """把 K8s CPU 用量字符串转成毫核。'125m' -> 125, '2' -> 2000, '500000n' -> 0.5"""
    if not value:
        return 0.0
    try:
        if value.endswith("m"):
            return float(value[:-1])
        if value.endswith("n"):
            return float(value[:-1]) / 1e6
        if value.endswith("u"):
            return float(value[:-1]) / 1000
        return float(value) * 1000
    except ValueError:
        return 0.0


def _parse_mem(value: str) -> float:
    """把 K8s 内存用量字符串转成 MiB。'256Mi' -> 256, '1Gi' -> 1024, '512Ki' -> 0.5"""
    if not value:
        return 0.0
    try:
        if value.endswith("Ki"):
            return float(value[:-2]) / 1024
        if value.endswith("Mi"):
            return float(value[:-2])
        if value.endswith("Gi"):
            return float(value[:-2]) * 1024
        if value.endswith("Ti"):
            return float(value[:-2]) * 1024 * 1024
        # 纯数字视为字节
        return float(value) / 1024 / 1024
    except ValueError:
        return 0.0


def _parse_pod(item: dict) -> dict:
    meta = item.get("metadata", {})
    status = item.get("status", {})
    container_statuses = status.get("containerStatuses") or []
    restarts = sum(int(c.get("restartCount", 0) or 0) for c in container_statuses)
    ready = bool(container_statuses) and all(
        bool(c.get("ready")) for c in container_statuses
    )
    return {
        "name": meta.get("name", ""),
        "phase": status.get("phase", ""),
        "ready": ready,
        "restarts": restarts,
        "pod_ip": status.get("podIP", ""),
        "node": status.get("nodeName", ""),
        "started_at": status.get("startTime", ""),
        "cpu_milli": None,
        "mem_mib": None,
    }


def _sum_usage(item: dict) -> tuple[float, float]:
    cpu = 0.0
    mem = 0.0
    for container in item.get("containers", []) or []:
        usage = container.get("usage", {}) or {}
        cpu += _parse_cpu(usage.get("cpu", ""))
        mem += _parse_mem(usage.get("memory", ""))
    return round(cpu, 1), round(mem, 1)


async def get_pod_metrics() -> dict:
    if not _in_cluster():
        return {"available": False, "reason": "not_in_cluster", "pods": []}

    token = (_SA_DIR / "token").read_text(encoding="utf-8").strip()
    ca = str(_SA_DIR / "ca.crt")
    ns_path = _SA_DIR / "namespace"
    namespace = ns_path.read_text(encoding="utf-8").strip() if ns_path.exists() else "default"
    headers = {"Authorization": f"Bearer {token}"}

    pods: list[dict] = []
    usage_available = False
    reason = "ok"

    async with httpx.AsyncClient(
        verify=ca, timeout=_TIMEOUT, headers=headers
    ) as client:
        # 1) Pod 状态
        try:
            r = await client.get(f"{_API}/api/v1/namespaces/{namespace}/pods")
            if r.status_code == 403:
                return {"available": False, "reason": "forbidden", "pods": []}
            r.raise_for_status()
            for item in (r.json().get("items") or []):
                pods.append(_parse_pod(item))
        except Exception as exc:  # noqa: BLE001 — 集群网络/解析异常统一降级
            return {
                "available": False,
                "reason": f"pods_error: {type(exc).__name__}",
                "pods": [],
            }

        # 2) Pod 资源用量（依赖 metrics-server）
        try:
            r = await client.get(
                f"{_API}/apis/metrics.k8s.io/v1beta1/namespaces/{namespace}/pods"
            )
            if r.status_code == 404:
                reason = "metrics_server_missing"
            else:
                r.raise_for_status()
                usage = {
                    it.get("metadata", {}).get("name"): it
                    for it in (r.json().get("items") or [])
                }
                usage_available = True
                for pod in pods:
                    item = usage.get(pod["name"])
                    if item:
                        cpu_m, mem_mi = _sum_usage(item)
                        pod["cpu_milli"] = cpu_m
                        pod["mem_mib"] = mem_mi
        except Exception:  # noqa: BLE001
            if reason == "ok":
                reason = "metrics_error"

    return {
        "available": True,
        "reason": reason,
        "namespace": namespace,
        "usage_available": usage_available,
        "pods": pods,
    }
