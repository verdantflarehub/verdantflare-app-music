"""Read an assigned Music3 Pod's startup identity without claiming readiness."""
from __future__ import annotations

import ipaddress
import re
import uuid
from urllib.parse import urlsplit

import httpx


def probe_startup_identity(pods: list[dict], service_url: str, *, transport=None) -> dict:
    """Probe one Kubernetes-selected private Pod's existing health endpoint.

    No proxy, credentials, cookies, redirects or user-selected destination are
    used. A warming guard's 503 is identity evidence, never model readiness.
    """
    try:
        origin = urlsplit(service_url)
    except ValueError:
        return {}
    if (origin.scheme != "http" or not origin.hostname or origin.username
            or origin.password or origin.path not in ("", "/") or origin.query or origin.fragment):
        return {}
    try:
        port = origin.port or 80
    except ValueError:
        return {}
    candidates = []
    for pod in pods:
        meta, status = pod.get("metadata", {}), pod.get("status", {})
        uid = meta.get("uid")
        if (not isinstance(uid, str) or not uid or meta.get("deletionTimestamp")
                or status.get("phase") != "Running"):
            continue
        try:
            address = ipaddress.ip_address(status.get("podIP", ""))
        except ValueError:
            continue
        if (not address.is_private or address.is_loopback or address.is_link_local
                or address.is_multicast or address.is_unspecified or address.is_reserved):
            continue
        containers = [c for c in status.get("containerStatuses", [])
                      if c.get("name") == "api" and c.get("state", {}).get("running")]
        if len(containers) == 1:
            candidates.append((uid, address, containers[0]))
    if len(candidates) != 1:
        return {}
    uid, address, container = candidates[0]
    host = f"[{address}]" if address.version == 6 else str(address)
    try:
        with httpx.Client(transport=transport, timeout=2.0, trust_env=False,
                          follow_redirects=False) as client:
            response = client.get(f"http://{host}:{port}/health")
        if response.status_code not in (200, 503) or len(response.content) > 65536:
            return {}
        payload = response.json()
    except (httpx.HTTPError, ValueError):
        return {}
    if not isinstance(payload, dict) or not isinstance(payload.get("runtime_identity"), dict):
        return {}
    identity = payload["runtime_identity"]
    expected_containers = {f"pod-{uid}-api"}
    if container.get("containerID"):
        expected_containers.add(container["containerID"])
    if identity.get("pod_uid") != uid or identity.get("container_id") not in expected_containers:
        return {}
    try:
        uuid.UUID(identity.get("boot_id", ""))
    except (ValueError, AttributeError, TypeError):
        return {}
    for field in ("supervisor_pid", "supervisor_starttime_ticks"):
        if type(identity.get(field)) is not int or identity[field] <= 0:
            return {}
    gpus = identity.get("visible_gpu_uuids")
    if (not isinstance(gpus, list) or len(gpus) != 2
            or any(not isinstance(g, str) or not re.fullmatch(r"GPU-[0-9a-fA-F-]{36}", g) for g in gpus)
            or len(set(gpus)) != 2):
        return {}
    return {key: identity[key] for key in (
        "pod_uid", "container_id", "boot_id", "supervisor_pid",
        "supervisor_starttime_ticks", "visible_gpu_uuids",
    )}


def same_runtime_identity(expected: dict, actual: dict) -> bool:
    fields = ("pod_uid", "container_id", "boot_id", "supervisor_pid", "supervisor_starttime_ticks")
    expected_gpus, actual_gpus = expected.get("visible_gpu_uuids"), actual.get("visible_gpu_uuids")
    return (all(expected.get(k) is not None and expected[k] == actual.get(k) for k in fields)
            and isinstance(expected_gpus, list) and isinstance(actual_gpus, list)
            and all(isinstance(g, str) for g in expected_gpus + actual_gpus)
            and bool(expected_gpus) and len(expected_gpus) == len(actual_gpus)
            and len(set(expected_gpus)) == len(expected_gpus)
            and set(expected_gpus) == set(actual_gpus))
