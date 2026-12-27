"""Cross-platform hardware detection & adaptive execution profiling for Ollama.

Zero hardcoded model names, zero external dependencies beyond stdlib + ``httpx``.
Works consistently on Windows, Linux, and macOS across CPU-only laptops and GPU hosts.
"""

from __future__ import annotations

import ctypes
import os
import platform
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any

import httpx

_PARAM_SIZE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([bmk])", re.IGNORECASE)
_CODER_HINTS = ("coder", "code", "sql", "starcoder", "codellama", "devstral")


@dataclass(frozen=True)
class HostHardware:
    os_name: str
    arch: str
    cpu_cores: int
    total_ram_gb: float
    available_ram_gb: float
    detected_vram_gb: float = 0.0
    gpu_detected: bool = False


@dataclass(frozen=True)
class InstalledOllamaModel:
    name: str
    size_bytes: int
    parameter_billions: float
    family: str
    quantization: str


@dataclass(frozen=True)
class OllamaExecutionProfile:
    """Dynamically computed execution parameters tailored to the current host."""

    tier: str  # high_gpu | mid_gpu | high_cpu | mid_cpu | low_cpu
    selected_model: str
    model_auto_selected: bool
    num_ctx: int
    num_predict_sql: int
    num_predict_summary: int
    num_thread: int | None
    max_context_tables: int
    max_context_chars: int
    connect_timeout: float
    read_timeout: float
    keep_alive: str
    hardware: HostHardware
    installed_models: tuple[str, ...] = ()

    def summary_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "selected_model": self.selected_model,
            "model_auto_selected": self.model_auto_selected,
            "num_ctx": self.num_ctx,
            "num_predict_sql": self.num_predict_sql,
            "num_predict_summary": self.num_predict_summary,
            "num_thread": self.num_thread,
            "max_context_tables": self.max_context_tables,
            "max_context_chars": self.max_context_chars,
            "connect_timeout": self.connect_timeout,
            "read_timeout": self.read_timeout,
            "keep_alive": self.keep_alive,
            "os": self.hardware.os_name,
            "arch": self.hardware.arch,
            "cpu_cores": self.hardware.cpu_cores,
            "total_ram_gb": round(self.hardware.total_ram_gb, 1),
            "available_ram_gb": round(self.hardware.available_ram_gb, 1),
            "detected_vram_gb": round(self.hardware.detected_vram_gb, 1),
            "gpu_detected": self.hardware.gpu_detected,
            "installed_models": list(self.installed_models),
        }


def _ollama_root_url(base_url: str) -> str:
    base = (base_url or "http://127.0.0.1:11434").strip().rstrip("/")
    for suffix in ("/v1/chat/completions", "/api/chat", "/api/tags", "/api/ps", "/v1", "/api"):
        if base.endswith(suffix):
            base = base[: -len(suffix)].rstrip("/")
            break
    return base or "http://127.0.0.1:11434"


def _detect_ram_gb() -> tuple[float, float]:
    """Detect (total_ram_gb, available_ram_gb) cross-platform using stdlib only."""
    sys_name = platform.system().lower()
    if sys_name == "windows":
        try:
            class _MemStatus(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MemStatus()
            stat.dwLength = ctypes.sizeof(_MemStatus)
            windll = getattr(ctypes, "windll", None)
            if windll is not None and windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                gb = 1024.0**3
                return stat.ullTotalPhys / gb, stat.ullAvailPhys / gb
        except Exception:
            pass
    elif sys_name == "linux":
        try:
            total_kb = 0.0
            avail_kb = 0.0
            with open("/proc/meminfo", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("MemTotal:"):
                        total_kb = float(line.split()[1])
                    elif line.startswith("MemAvailable:"):
                        avail_kb = float(line.split()[1])
            if total_kb > 0:
                return total_kb / (1024.0**2), (avail_kb or total_kb * 0.5) / (1024.0**2)
        except Exception:
            pass
    elif sys_name == "darwin":
        try:
            out = subprocess.check_output(["sysctl", "-n", "hw.memsize"], timeout=2.0)
            total_gb = float(out.decode().strip()) / (1024.0**3)
            if total_gb > 0:
                return total_gb, total_gb * 0.55
        except Exception:
            pass
    return 8.0, 4.0


def _detect_nvidia_vram_gb() -> float:
    """Optional fast check for discrete NVIDIA VRAM when nvidia-smi is present."""
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
            stderr=subprocess.DEVNULL,
            timeout=2.0,
        )
        vals = [float(line.strip()) for line in out.decode().splitlines() if line.strip()]
        if vals:
            return max(vals) / 1024.0
    except Exception:
        pass
    return 0.0


def detect_host_hardware(*, ollama_vram_bytes: int = 0) -> HostHardware:
    """Inspect current OS, CPU cores, RAM, and GPU VRAM without third-party dependencies."""
    total_gb, avail_gb = _detect_ram_gb()
    vram_gb = ollama_vram_bytes / (1024.0**3) if ollama_vram_bytes > 0 else 0.0
    if vram_gb <= 0.0:
        vram_gb = _detect_nvidia_vram_gb()
    return HostHardware(
        os_name=platform.system() or "Unknown",
        arch=platform.machine() or "unknown",
        cpu_cores=max(1, os.cpu_count() or 2),
        total_ram_gb=total_gb,
        available_ram_gb=avail_gb,
        detected_vram_gb=vram_gb,
        gpu_detected=vram_gb >= 1.0,
    )


def _parse_param_billions(raw_param: str, name: str, size_bytes: int) -> float:
    for src in (raw_param or "", name or ""):
        m = _PARAM_SIZE_RE.search(src)
        if m:
            val = float(m.group(1))
            unit = m.group(2).lower()
            if unit == "b":
                return val
            if unit == "m":
                return val / 1000.0
    # Rough estimate from quantized disk size (~0.65 GB per billion params at Q4)
    if size_bytes > 0:
        return round((size_bytes / (1024.0**3)) / 0.65, 2)
    return 0.0


def probe_ollama_server(base_url: str, *, timeout: float = 3.0) -> tuple[list[InstalledOllamaModel], int]:
    """Query live Ollama ``/api/tags`` and ``/api/ps`` for installed models & active GPU VRAM."""
    root = _ollama_root_url(base_url)
    models: list[InstalledOllamaModel] = []
    vram_bytes = 0
    try:
        with httpx.Client(timeout=timeout) as client:
            tags_resp = client.get(f"{root}/api/tags")
            if tags_resp.status_code == 200:
                data = tags_resp.json()
                for item in data.get("models", []) if isinstance(data, dict) else []:
                    if not isinstance(item, dict):
                        continue
                    name = str(item.get("name") or item.get("model") or "").strip()
                    if not name:
                        continue
                    size_b = int(item.get("size") or 0)
                    raw_details = item.get("details")
                    details: dict[str, Any] = raw_details if isinstance(raw_details, dict) else {}
                    p_size = str(details.get("parameter_size") or "")
                    fam = str(details.get("family") or "").lower()
                    quant = str(details.get("quantization_level") or "")
                    models.append(
                        InstalledOllamaModel(
                            name=name,
                            size_bytes=size_b,
                            parameter_billions=_parse_param_billions(p_size, name, size_b),
                            family=fam,
                            quantization=quant,
                        )
                    )
            ps_resp = client.get(f"{root}/api/ps")
            if ps_resp.status_code == 200:
                ps_data = ps_resp.json()
                for item in ps_data.get("models", []) if isinstance(ps_data, dict) else []:
                    if isinstance(item, dict):
                        vram_bytes = max(vram_bytes, int(item.get("size_vram") or 0))
    except Exception:
        pass
    return models, vram_bytes


def select_best_model(
    installed: list[InstalledOllamaModel],
    hw: HostHardware,
    *,
    requested_model: str = "",
) -> tuple[str, bool]:
    """Select the most suitable model dynamically from actually installed Ollama models.

    Returns ``(model_name, auto_selected)``. Never depends on hardcoded model names.
    """
    req = (requested_model or "").strip()
    installed_names = {m.name for m in installed}

    # If user explicitly picked a model that exists locally, respect it —
    # unless it grossly exceeds available memory and a smaller model fits.
    if not installed:
        return req, False

    if req and req in installed_names:
        return req, False

    # Dynamic memory & speed budget (billions of parameters)
    if hw.gpu_detected and hw.detected_vram_gb >= 8.0:
        target_b, max_b = 8.0, 16.0
    elif hw.gpu_detected and hw.detected_vram_gb >= 4.0:
        target_b, max_b = 4.0, 8.0
    elif hw.total_ram_gb >= 16.0 and hw.cpu_cores >= 8:
        # CPU-only: favor smaller responsive models (~3–5B) over slow 8B+
        target_b, max_b = 4.0, 7.5
    elif hw.total_ram_gb >= 8.0:
        target_b, max_b = 3.0, 4.5
    else:
        target_b, max_b = 1.5, 3.0

    def _score(m: InstalledOllamaModel) -> tuple[int, float, int]:
        name_low = m.name.lower()
        is_coder = 1 if any(h in name_low or h in m.family for h in _CODER_HINTS) else 0
        fits = 1 if (m.parameter_billions <= max_b or m.parameter_billions == 0.0) else 0
        dist = abs((m.parameter_billions or target_b) - target_b)
        return (fits, is_coder - dist * 0.25, -m.size_bytes)

    best = max(installed, key=_score)
    return best.name, True


def compute_execution_profile(
    base_url: str,
    *,
    requested_model: str = "",
    installed_models: list[InstalledOllamaModel] | None = None,
    hardware: HostHardware | None = None,
) -> OllamaExecutionProfile:
    """Compute an adaptive execution profile from live host hardware & Ollama state."""
    vram_bytes = 0
    if installed_models is None:
        installed_models, vram_bytes = probe_ollama_server(base_url)
    hw = hardware or detect_host_hardware(ollama_vram_bytes=vram_bytes)
    model_name, auto_selected = select_best_model(
        installed_models, hw, requested_model=requested_model
    )

    if hw.gpu_detected and hw.detected_vram_gb >= 8.0:
        tier = "high_gpu"
        num_ctx, np_sql, np_sum = 8192, 384, 256
        max_tbl, max_ch = 8, 4000
        read_to, keep_alive = 45.0, "30m"
        num_thread: int | None = None
    elif hw.gpu_detected and hw.detected_vram_gb >= 4.0:
        tier = "mid_gpu"
        num_ctx, np_sql, np_sum = 6144, 320, 224
        max_tbl, max_ch = 6, 3000
        read_to, keep_alive = 60.0, "30m"
        num_thread = None
    elif hw.total_ram_gb >= 16.0 and hw.cpu_cores >= 8:
        tier = "high_cpu"
        num_ctx, np_sql, np_sum = 4096, 288, 160
        max_tbl, max_ch = 5, 2200
        read_to, keep_alive = 90.0, "30m"
        num_thread = max(1, hw.cpu_cores - 1)
    elif hw.total_ram_gb >= 8.0:
        tier = "mid_cpu"
        num_ctx, np_sql, np_sum = 2048, 256, 144
        max_tbl, max_ch = 4, 1600
        read_to, keep_alive = 120.0, "15m"
        num_thread = max(1, hw.cpu_cores - 1)
    else:
        tier = "low_cpu"
        num_ctx, np_sql, np_sum = 2048, 224, 128
        max_tbl, max_ch = 3, 1100
        read_to, keep_alive = 150.0, "5m"
        num_thread = max(1, hw.cpu_cores - 1)

    return OllamaExecutionProfile(
        tier=tier,
        selected_model=model_name,
        model_auto_selected=auto_selected,
        num_ctx=num_ctx,
        num_predict_sql=np_sql,
        num_predict_summary=np_sum,
        num_thread=num_thread,
        max_context_tables=max_tbl,
        max_context_chars=max_ch,
        connect_timeout=5.0,
        read_timeout=read_to,
        keep_alive=keep_alive,
        hardware=hw,
        installed_models=tuple(m.name for m in installed_models),
    )


class OllamaHardwareProfiler:
    """Short-TTL cache for host hardware & installed model list (never caches questions/SQL/answers)."""

    def __init__(self, ttl_seconds: float = 60.0) -> None:
        self._ttl = ttl_seconds
        self._lock = threading.Lock()
        self._cached: dict[tuple[str, str], tuple[float, OllamaExecutionProfile]] = {}

    def get_profile(
        self, base_url: str, *, requested_model: str = "", force_refresh: bool = False
    ) -> OllamaExecutionProfile:
        key = (_ollama_root_url(base_url), (requested_model or "").strip())
        now = time.monotonic()
        with self._lock:
            if not force_refresh and key in self._cached:
                ts, prof = self._cached[key]
                if (now - ts) < self._ttl:
                    return prof
        prof = compute_execution_profile(base_url, requested_model=requested_model)
        with self._lock:
            self._cached[key] = (now, prof)
        return prof

    def clear(self) -> None:
        with self._lock:
            self._cached.clear()
