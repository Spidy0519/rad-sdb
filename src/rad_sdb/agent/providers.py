"""Hot-swappable AI provider configuration, presets, and zero-LangChain HTTP adapters."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, Field

from rad_sdb.core.config import get_settings
from rad_sdb.core.secrets import SecretRef, SecretResolver

from .ollama_runtime import OllamaExecutionProfile, OllamaHardwareProfiler

_ENV_VAR_NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")


def _validate_ai_base_url(base_url: str, *, provider: str = "") -> str:
    """Block SSRF targets (non-http(s) schemes, cloud metadata IPs, and disallowed private LAN IPs)."""
    clean = (base_url or "").strip()
    if not clean:
        return clean
    parsed = urlparse(clean)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Unsupported AI base URL scheme '{parsed.scheme}'. Only http/https are allowed.")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("AI base URL must include a valid hostname.")

    allow_private = bool(get_settings().allow_private_ai_urls)
    is_loopback_host = host in ("localhost", "127.0.0.1", "::1")

    # Resolve host to check IP ranges (never block DNS failure during offline config save,
    # unless host itself is already an IP literal).
    ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    try:
        ips.append(ipaddress.ip_address(host))
    except ValueError:
        try:
            for info in socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), proto=socket.IPPROTO_TCP):
                ip_str = str(info[4][0])
                ips.append(ipaddress.ip_address(ip_str))
        except Exception:
            pass

    for ip in ips:
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
            raise ValueError(f"AI base URL points to a blocked link-local/metadata/unspecified address ({ip}).")
        if ip.is_loopback:
            continue
        if ip.is_private and not allow_private:
            raise ValueError(
                f"AI base URL points to a private network address ({ip}). "
                "Set UDB_ALLOW_PRIVATE_AI_URLS=true only if you trust this LAN endpoint."
            )
    if not is_loopback_host and host.endswith(".internal") and not allow_private:
        raise ValueError(f"AI base URL host '{host}' is blocked as an internal metadata domain.")
    return clean


class ProviderPreset(BaseModel, frozen=True):
    id: str
    label: str
    default_model: str
    default_base_url: str
    default_env_var: str
    requires_key: bool
    description: str
    available_models: tuple[str, ...] = ()


PROVIDER_PRESETS: tuple[ProviderPreset, ...] = (
    ProviderPreset(
        id="builtin",
        label="Local Planner",
        default_model="udb-deterministic-v1",
        default_base_url="",
        default_env_var="",
        requires_key=False,
        description="Offline SQL planner (no API key)",
        available_models=("udb-deterministic-v1",),
    ),
    ProviderPreset(
        id="openai",
        label="OpenAI",
        default_model="gpt-5.4-mini",
        default_base_url="https://api.openai.com/v1",
        default_env_var="OPENAI_API_KEY",
        requires_key=True,
        description="GPT-5.4 mini, GPT-5.4 & more",
        available_models=("gpt-5.4-mini", "gpt-5.4", "gpt-4o-mini", "gpt-4o"),
    ),
    ProviderPreset(
        id="anthropic",
        label="Anthropic",
        default_model="claude-sonnet-5-6",
        default_base_url="https://api.anthropic.com/v1",
        default_env_var="ANTHROPIC_API_KEY",
        requires_key=True,
        description="Claude Sonnet, Haiku & Opus",
        available_models=(
            "claude-sonnet-5-6",
            "claude-haiku-5-5",
            "claude-opus-5-6",
            "claude-sonnet-4-6",
        ),
    ),
    ProviderPreset(
        id="groq",
        label="Groq",
        default_model="openai/gpt-oss-120b",
        default_base_url="https://api.groq.com/openai/v1",
        default_env_var="GROQ_API_KEY",
        requires_key=True,
        description="Ultra-fast inference",
        available_models=(
            "openai/gpt-oss-120b",
            "openai/gpt-oss-20b",
            "llama-3.1-8b-instant",
            "llama-3.3-70b-versatile",
        ),
    ),
    ProviderPreset(
        id="deepseek",
        label="DeepSeek",
        default_model="deepseek-flash",
        default_base_url="https://api.deepseek.com/v1",
        default_env_var="DEEPSEEK_API_KEY",
        requires_key=True,
        description="DeepSeek-V4 Flash & Pro",
        available_models=("deepseek-flash", "deepseek-v4-flash", "deepseek-v4-pro"),
    ),
    ProviderPreset(
        id="gemini",
        label="Gemini",
        default_model="gemini-3.5-flash-lite",
        default_base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        default_env_var="GEMINI_API_KEY",
        requires_key=True,
        description="Gemini 3.5 Flash-Lite, 3.x & Latest",
        available_models=(
            "gemini-3.5-flash-lite",
            "gemini-3.6-flash",
            "gemini-3.8-flash",
            "gemini-3.1-pro",
            "gemini-flash-latest",
            "gemini-pro-latest",
        ),
    ),
    ProviderPreset(
        id="ollama",
        label="Ollama",
        default_model="qwen2.5-coder:7b",
        default_base_url="http://127.0.0.1:11434/v1",
        default_env_var="",
        requires_key=False,
        description="Run models locally",
        available_models=("qwen2.5-coder:7b", "llama3.1:8b", "deepseek-r1:8b", "codellama:7b"),
    ),
    ProviderPreset(
        id="huggingface",
        label="HuggingFace",
        default_model="Qwen/Qwen2.5-Coder-32B-Instruct",
        default_base_url="https://router.huggingface.co/v1",
        default_env_var="HF_API_KEY",
        requires_key=True,
        description="Open-source models",
        available_models=(
            "Qwen/Qwen2.5-Coder-32B-Instruct",
            "meta-llama/Llama-3.3-70B-Instruct",
            "mistralai/Mistral-7B-Instruct-v0.3",
        ),
    ),
    ProviderPreset(
        id="qwen",
        label="Qwen",
        default_model="qwen-plus",
        default_base_url="https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
        default_env_var="DASHSCOPE_API_KEY",
        requires_key=True,
        description="Qwen / Alibaba Cloud",
        available_models=("qwen-plus", "qwen-turbo", "qwen-max", "qwen2.5-coder-32b-instruct"),
    ),
    ProviderPreset(
        id="meta",
        label="Meta",
        default_model="Llama-4-Maverick-17B-128E-Instruct-FP8",
        default_base_url="https://api.llama.com/compat/v1",
        default_env_var="LLAMA_API_KEY",
        requires_key=True,
        description="Llama 4 Maverick, Scout & 3.3",
        available_models=(
            "Llama-4-Maverick-17B-128E-Instruct-FP8",
            "Llama-4-Scout-17B-16E-Instruct-FP8",
            "Llama-3.3-70B-Instruct",
            "Llama-3.3-8B-Instruct",
        ),
    ),
    ProviderPreset(
        id="nvidia",
        label="NVIDIA",
        default_model="meta/llama-3.3-70b-instruct",
        default_base_url="https://integrate.api.nvidia.com/v1",
        default_env_var="NVIDIA_API_KEY",
        requires_key=True,
        description="NVIDIA NIM & Nemotron models",
        available_models=(
            "meta/llama-3.3-70b-instruct",
            "nvidia/llama-3.1-nemotron-70b-instruct",
            "qwen/qwen2.5-coder-32b-instruct",
            "deepseek-ai/deepseek-r1",
        ),
    ),
    ProviderPreset(
        id="openrouter",
        label="OpenRouter",
        default_model="meta-llama/llama-3.3-70b-instruct",
        default_base_url="https://openrouter.ai/api/v1",
        default_env_var="OPENROUTER_API_KEY",
        requires_key=True,
        description="Unified gateway (100+ models)",
        available_models=(
            "meta-llama/llama-3.3-70b-instruct",
            "nvidia/llama-3.1-nemotron-70b-instruct",
            "openai/gpt-4o-mini",
            "anthropic/claude-3.5-sonnet",
            "google/gemini-2.5-flash",
        ),
    ),
    ProviderPreset(
        id="freellmapi",
        label="FreeLLMAPI",
        default_model="auto",
        default_base_url="http://127.0.0.1:31415/v1",
        default_env_var="FREELLMAPI_API_KEY",
        requires_key=True,
        description="Local proxy · auto key rotation",
        available_models=("auto",),
    ),
    ProviderPreset(
        id="custom",
        label="Custom API",
        default_model="",
        default_base_url="",
        default_env_var="UDB_CUSTOM_LLM_KEY",
        requires_key=False,
        description="OpenAI-compatible endpoint",
        available_models=(),
    ),
)

PRESET_MAP: dict[str, ProviderPreset] = {p.id: p for p in PROVIDER_PRESETS}


class AIProviderConfig(BaseModel, frozen=True):
    """Persisted-safe config (never holds plaintext API keys)."""

    provider: str = Field(default="builtin")
    model: str = Field(default="udb-deterministic-v1")
    base_url: str = Field(default="")
    secret_ref_uri: str = Field(default="none://")
    temperature: float = Field(default=0.0, ge=0.0, le=1.0)
    max_rows: int = Field(default=200, ge=1, le=500)


class InMemoryKeyVault:
    """Session-only in-memory key vault for hot-swapped runtime keys (never written to disk)."""

    def __init__(self) -> None:
        self._keys: dict[str, str] = {}

    def set_key(self, provider: str, api_key: str) -> None:
        clean = api_key.strip()
        if clean:
            self._keys[provider] = clean

    def clear_key(self, provider: str) -> None:
        self._keys.pop(provider, None)

    def get_key(self, provider: str) -> str | None:
        return self._keys.get(provider)

    def masked_preview(self, provider: str) -> str | None:
        val = self._keys.get(provider)
        if not val:
            return None
        if len(val) <= 6:
            return "***"
        return f"***{val[-4:]}"


_LIMIT_MARKERS = (
    "429",
    "503",
    "502",
    "504",
    "rate limit",
    "rate_limit",
    "quota",
    "resource_exhausted",
    "resource exhausted",
    "overloaded",
    "high demand",
    "unavailable",
    "too many requests",
    "insufficient_quota",
    "credit balance",
    "billing",
)


def is_limit_or_unavailable_error(exc: Exception) -> bool:
    """Return True when an LLM error indicates rate limit, quota exhaustion, or temporary overload."""
    msg = str(exc).lower()
    return any(tok in msg for tok in _LIMIT_MARKERS)


def _load_env_file(env_path: Path) -> None:
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip()
        val = v.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def _upsert_env_var(env_path: Path, var_name: str, value: str) -> None:
    clean_name = var_name.strip()
    if not _ENV_VAR_NAME_RE.match(clean_name):
        raise ValueError(f"Invalid environment variable name '{var_name}'.")
    if any(ch in value for ch in ("\r", "\n", "\x00")):
        raise ValueError("Environment variable values must not contain newline or NUL characters.")
    env_path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = (
        env_path.read_text(encoding="utf-8").splitlines() if env_path.is_file() else []
    )
    updated = False
    new_lines: list[str] = []
    for raw_line in lines:
        stripped = raw_line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k, _ = stripped.split("=", 1)
            if k.strip() == clean_name:
                new_lines.append(f"{clean_name}={value}")
                updated = True
                continue
        new_lines.append(raw_line)
    if not updated:
        new_lines.append(f"{clean_name}={value}")
    tmp = env_path.with_suffix(".env.tmp")
    tmp.write_text("\n".join(new_lines).rstrip() + "\n", encoding="utf-8")
    os.replace(tmp, env_path)
    os.environ[clean_name] = value


def _remove_env_var(env_path: Path, var_name: str) -> None:
    clean_name = var_name.strip()
    if not _ENV_VAR_NAME_RE.match(clean_name):
        raise ValueError(f"Invalid environment variable name '{var_name}'.")
    os.environ.pop(clean_name, None)
    if not env_path.is_file():
        return
    lines = env_path.read_text(encoding="utf-8").splitlines()
    kept = []
    for raw_line in lines:
        stripped = raw_line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k, _ = stripped.split("=", 1)
            if k.strip() == clean_name:
                continue
        kept.append(raw_line)
    tmp = env_path.with_suffix(".env.tmp")
    content = "\n".join(kept).rstrip() + "\n" if kept else ""
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, env_path)


def _env_var_name_for_config(cfg: AIProviderConfig) -> str | None:
    if cfg.secret_ref_uri and cfg.secret_ref_uri.startswith("env://"):
        name = cfg.secret_ref_uri.removeprefix("env://").strip()
        if name:
            return name
    preset = PRESET_MAP.get(cfg.provider)
    return preset.default_env_var if preset and preset.default_env_var else None


class SavedAIConnection(BaseModel, frozen=True):
    """Non-secret saved provider connection (keys live exclusively in .env / env vars)."""

    provider: str
    model: str
    base_url: str = ""
    secret_ref_uri: str = "none://"
    temperature: float = 0.0
    max_rows: int = 200
    priority: int = 1
    enabled: bool = True


class OllamaSettings(BaseModel, frozen=True):
    """Configurable native Ollama ``/api/chat`` optimization settings."""

    optimize_enabled: bool = True
    adaptive_hardware: bool = True
    keep_alive: str = "30m"
    num_ctx: int = 4096
    num_predict_sql: int = 160
    num_predict_summary: int = 160
    max_context_tables: int = 4
    max_context_chars: int = 1600
    connect_timeout: float = 5.0
    read_timeout: float = 60.0
    disable_thinking: bool = True
    max_sql_retries: int = 1
    history_turns: int = 3

    @classmethod
    def from_app_settings(cls, settings: Any) -> OllamaSettings:
        return cls(
            optimize_enabled=bool(getattr(settings, "ollama_optimize_enabled", True)),
            adaptive_hardware=bool(getattr(settings, "ollama_adaptive_hardware", True)),
            keep_alive=str(getattr(settings, "ollama_keep_alive", "30m")),
            num_ctx=int(getattr(settings, "ollama_num_ctx", 4096)),
            num_predict_sql=int(getattr(settings, "ollama_num_predict_sql", 160)),
            num_predict_summary=int(getattr(settings, "ollama_num_predict_summary", 160)),
            max_context_tables=int(getattr(settings, "ollama_max_context_tables", 4)),
            max_context_chars=int(getattr(settings, "ollama_max_context_chars", 1600)),
            connect_timeout=float(getattr(settings, "ollama_connect_timeout", 5.0)),
            read_timeout=float(getattr(settings, "ollama_read_timeout", 60.0)),
            disable_thinking=bool(getattr(settings, "ollama_disable_thinking", True)),
            max_sql_retries=int(getattr(settings, "ollama_max_sql_retries", 1)),
            history_turns=int(getattr(settings, "ollama_history_turns", 4)),
        )


@dataclass(frozen=True)
class OllamaCallMetrics:
    """Native timing & token metrics reported directly by Ollama ``/api/chat``."""

    load_duration_ms: float = 0.0
    prompt_eval_duration_ms: float = 0.0
    eval_duration_ms: float = 0.0
    total_duration_ms: float = 0.0
    prompt_eval_count: int = 0
    eval_count: int = 0
    prompt_chars: int = 0
    estimated_prompt_tokens: int = 0
    thinking_fallback_used: bool = False


_FREELLMAPI_CANDIDATE_URLS: tuple[tuple[int, str], ...] = (
    (31415, "http://127.0.0.1:31415/v1"),
    (3001, "http://127.0.0.1:3001/v1"),
)
_freellmapi_cache: tuple[float, dict[str, Any]] | None = None
_freellmapi_lock = threading.Lock()


def detect_freellmapi_server(
    *,
    candidates: tuple[tuple[int, str], ...] = _FREELLMAPI_CANDIDATE_URLS,
    timeout: float = 0.6,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Check whether a local FreeLLMAPI proxy is listening (never reads private files or keys)."""
    import time

    global _freellmapi_cache
    now = time.monotonic()
    if use_cache:
        with _freellmapi_lock:
            if _freellmapi_cache is not None and (now - _freellmapi_cache[0]) < 15.0:
                return dict(_freellmapi_cache[1])

    result: dict[str, Any] = {
        "running": False,
        "port": None,
        "base_url": "http://127.0.0.1:31415/v1",
    }
    try:
        with httpx.Client(timeout=httpx.Timeout(connect=timeout, read=timeout, write=timeout, pool=timeout)) as client:
            for port, base in candidates:
                try:
                    resp = client.get(f"{base}/models")
                    # FreeLLMAPI returns 200 (authorized) or 401 JSON (running, awaiting unified key)
                    ctype = (resp.headers.get("content-type") or "").lower()
                    if resp.status_code in (200, 401) and ("json" in ctype or "error" in resp.text.lower() or "data" in resp.text.lower()):
                        result = {"running": True, "port": port, "base_url": base}
                        break
                except Exception:
                    continue
    except Exception:
        pass

    if use_cache:
        with _freellmapi_lock:
            _freellmapi_cache = (now, dict(result))
    return result


class HotSwapAIManager:
    """Holds active AI provider, multi-API failover chain, and optional .env key persistence."""

    def __init__(
        self,
        secret_resolver: SecretResolver,
        *,
        env_path: str | Path | None = None,
        config_path: str | Path | None = None,
        ollama_settings: OllamaSettings | None = None,
        initial_config: AIProviderConfig | None = None,
        initial_api_key: str | None = None,
        persist_enabled: bool = True,
    ) -> None:
        self._resolver = secret_resolver
        self._vault = InMemoryKeyVault()
        self._env_path = Path(env_path) if (env_path and persist_enabled) else None
        self._config_path = Path(config_path) if (config_path and persist_enabled) else None
        self._ollama_settings = ollama_settings or OllamaSettings()
        self._ollama_profiler = OllamaHardwareProfiler(ttl_seconds=60.0)
        self._ollama_clients: dict[tuple[str, str], OllamaNativeLLM] = {}
        self._openai_clients: dict[tuple[str, str, str, str, float], OpenAICompatibleLLM] = {}
        self._lock = threading.Lock()
        self._config = initial_config or AIProviderConfig()
        self._connections: dict[str, SavedAIConnection] = {}
        self._auto_failover: bool = initial_config is None
        self._last_errors: dict[str, str] = {}

        if initial_api_key and initial_config is not None:
            self._vault.set_key(initial_config.provider, initial_api_key)
        if self._env_path is not None:
            _load_env_file(self._env_path)
        if self._config_path is not None:
            self._load_saved_state()

    @property
    def ollama_settings(self) -> OllamaSettings:
        return self._ollama_settings

    def is_ollama_optimized(self) -> bool:
        """Return True ONLY when the active provider is Ollama and the opt-in flag is enabled."""
        return self._config.provider == "ollama" and self._ollama_settings.optimize_enabled

    def close(self) -> None:
        """Close any cached persistent HTTP clients (Ollama & OpenAI-compatible)."""
        with self._lock:
            ol_clients = list(self._ollama_clients.values())
            self._ollama_clients.clear()
            oa_clients = list(self._openai_clients.values())
            self._openai_clients.clear()
        for cl in ol_clients:
            cl.close()
        for ocl in oa_clients:
            ocl.close()

    def _load_saved_state(self) -> None:
        if self._config_path is None or not self._config_path.is_file():
            return
        try:
            raw = json.loads(self._config_path.read_text(encoding="utf-8") or "{}")
            self._auto_failover = bool(raw.get("auto_failover", True))
            for item in raw.get("connections", []):
                conn = SavedAIConnection.model_validate(item)
                self._connections[conn.provider] = conn
            active_data = raw.get("active")
            if isinstance(active_data, dict):
                self._config = AIProviderConfig.model_validate(active_data)
        except Exception:
            pass

    def _persist_state(self) -> None:
        if self._config_path is None:
            return
        self._config_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "active": self._config.model_dump(),
            "auto_failover": self._auto_failover,
            "connections": [
                c.model_dump()
                for c in sorted(self._connections.values(), key=lambda x: (x.priority, x.provider))
            ],
        }
        tmp = self._config_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp, self._config_path)

    @property
    def config(self) -> AIProviderConfig:
        return self._config

    @property
    def auto_failover(self) -> bool:
        return self._auto_failover

    def _resolve_api_key(self, cfg: AIProviderConfig) -> str | None:
        runtime = self._vault.get_key(cfg.provider)
        if runtime:
            return runtime
        if cfg.secret_ref_uri and cfg.secret_ref_uri != "none://":
            try:
                return self._resolver.resolve(SecretRef(uri=cfg.secret_ref_uri))
            except Exception:
                return None
        preset = PRESET_MAP.get(cfg.provider)
        if preset and preset.default_env_var:
            return os.environ.get(preset.default_env_var)
        return None

    def _key_preview_for(self, cfg: AIProviderConfig) -> tuple[bool, str | None]:
        resolved = self._resolve_api_key(cfg)
        rt = self._vault.masked_preview(cfg.provider)
        if rt:
            env_name = _env_var_name_for_config(cfg)
            if self._env_path is not None and env_name and os.environ.get(env_name):
                return True, f"env:{rt}"
            return True, rt
        if resolved:
            tail = f"***{resolved[-4:]}" if len(resolved) > 4 else "***"
            return True, f"env:{tail}"
        return False, None

    def public_state(self) -> dict[str, Any]:
        cfg = self._config
        has_key, preview = self._key_preview_for(cfg)
        store_entries: list[dict[str, Any]] = []
        for p in PROVIDER_PRESETS:
            saved = self._connections.get(p.id)
            probe_cfg = AIProviderConfig(
                provider=p.id,
                model=saved.model if saved else p.default_model,
                base_url=saved.base_url if saved else p.default_base_url,
                secret_ref_uri=saved.secret_ref_uri if saved else (f"env://{p.default_env_var}" if p.default_env_var else "none://"),
                temperature=saved.temperature if saved else 0.0,
                max_rows=saved.max_rows if saved else 200,
            )
            p_has_k, p_preview = self._key_preview_for(probe_cfg)
            store_entries.append(
                {
                    "id": p.id,
                    "label": p.label,
                    "default_model": p.default_model,
                    "model": probe_cfg.model,
                    "default_base_url": p.default_base_url,
                    "base_url": probe_cfg.base_url,
                    "default_env_var": p.default_env_var,
                    "secret_ref_uri": probe_cfg.secret_ref_uri,
                    "requires_key": p.requires_key,
                    "description": p.description,
                    "is_active": p.id == cfg.provider,
                    "is_saved": saved is not None,
                    "enabled": saved.enabled if saved else True,
                    "priority": saved.priority if saved else 999,
                    "has_key": p_has_k,
                    "key_preview": p_preview,
                    "last_error": self._last_errors.get(p.id),
                }
            )
        connected_list = sorted(
            [e for e in store_entries if e["is_saved"] or e["has_key"] or e["is_active"]],
            key=lambda e: (0 if e["is_active"] else 1, e["priority"], e["id"]),
        )
        return {
            "config": cfg.model_dump(),
            "has_api_key": has_key,
            "key_preview": preview,
            "using_runtime_key": self._vault.get_key(cfg.provider) is not None,
            "auto_failover": self._auto_failover,
            "env_file_path": str(self._env_path) if self._env_path else None,
            "presets": [p.model_dump() for p in PROVIDER_PRESETS],
            "store": store_entries,
            "connections": connected_list,
            "ollama_profile": (
                prof.summary_dict()
                if (prof := self.resolve_ollama_profile()) is not None
                else None
            ),
            "freellmapi_status": detect_freellmapi_server(),
        }

    def update(
        self,
        *,
        provider: str,
        model: str | None = None,
        base_url: str | None = None,
        secret_ref_uri: str | None = None,
        runtime_api_key: str | None = None,
        clear_runtime_key: bool = False,
        temperature: float = 0.0,
        max_rows: int = 200,
        enabled: bool = True,
        priority: int | None = None,
        activate: bool = True,
    ) -> dict[str, Any]:
        with self._lock:
            key = provider.strip().lower()
            preset = PRESET_MAP.get(key)
            if preset is None:
                raise ValueError(f"Unsupported AI provider '{provider}'.")

            existing = self._connections.get(key)
            final_model = (model or (existing.model if existing else preset.default_model)).strip()
            final_base = (
                base_url
                if base_url is not None and base_url.strip()
                else (existing.base_url if existing and existing.base_url else preset.default_base_url)
            ).strip()
            if final_base:
                final_base = _validate_ai_base_url(final_base, provider=key)
            default_ref = f"env://{preset.default_env_var}" if preset.default_env_var else "none://"
            final_ref = (secret_ref_uri or (existing.secret_ref_uri if existing else default_ref)).strip()
            SecretRef(uri=final_ref)  # validate URI scheme

            if clear_runtime_key:
                self._vault.clear_key(key)
                env_var = _env_var_name_for_config(
                    AIProviderConfig(provider=key, secret_ref_uri=final_ref)
                )
                if self._env_path is not None and env_var:
                    _remove_env_var(self._env_path, env_var)
            elif runtime_api_key and runtime_api_key.strip():
                clean_key = runtime_api_key.strip()
                env_var = _env_var_name_for_config(
                    AIProviderConfig(provider=key, secret_ref_uri=final_ref)
                )
                if self._env_path is not None and env_var:
                    _upsert_env_var(self._env_path, env_var, clean_key)
                    final_ref = f"env://{env_var}"
                    self._vault.clear_key(key)
                else:
                    self._vault.set_key(key, clean_key)

            next_priority = (
                priority
                if priority is not None
                else (existing.priority if existing else len(self._connections) + 1)
            )
            if key != "builtin":
                self._connections[key] = SavedAIConnection(
                    provider=key,
                    model=final_model,
                    base_url=final_base,
                    secret_ref_uri=final_ref,
                    temperature=temperature,
                    max_rows=max_rows,
                    priority=next_priority,
                    enabled=enabled,
                )
            self._last_errors.pop(key, None)

            if activate:
                self._config = AIProviderConfig(
                    provider=key,
                    model=final_model,
                    base_url=final_base,
                    secret_ref_uri=final_ref,
                    temperature=temperature,
                    max_rows=max_rows,
                )
            self._persist_state()
        if (
            activate
            and self._config_path is not None
            and self._config.provider == "ollama"
            and self._ollama_settings.optimize_enabled
        ):
            self.prewarm_ollama_async()
        return self.public_state()

    def prewarm_ollama_async(self) -> None:
        """Warm the active Ollama model in RAM in the background so first chat skips cold load_duration."""
        cfg = self._config
        if cfg.provider != "ollama" or not self._ollama_settings.optimize_enabled or not cfg.model:
            return

        def _warm() -> None:
            try:
                client = self._get_ollama_client(cfg)
                client.chat("ok", system="Reply ok", num_predict=4)
            except Exception:
                pass

        threading.Thread(target=_warm, daemon=True).start()

    def remove_connection(self, provider: str, *, remove_key: bool = False) -> dict[str, Any]:
        with self._lock:
            key = provider.strip().lower()
            removed = self._connections.pop(key, None)
            self._last_errors.pop(key, None)
            if remove_key:
                self._vault.clear_key(key)
                env_var = None
                if removed is not None:
                    env_var = _env_var_name_for_config(
                        AIProviderConfig(provider=key, secret_ref_uri=removed.secret_ref_uri)
                    )
                if env_var is None:
                    preset = PRESET_MAP.get(key)
                    env_var = preset.default_env_var if preset and preset.default_env_var else None
                if self._env_path is not None and env_var:
                    _remove_env_var(self._env_path, env_var)
            if self._config.provider == key:
                next_conn = next(
                    iter(sorted(self._connections.values(), key=lambda x: (x.priority, x.provider))),
                    None,
                )
                if next_conn is not None:
                    self._config = AIProviderConfig(
                        provider=next_conn.provider,
                        model=next_conn.model,
                        base_url=next_conn.base_url,
                        secret_ref_uri=next_conn.secret_ref_uri,
                        temperature=next_conn.temperature,
                        max_rows=next_conn.max_rows,
                    )
                else:
                    self._config = AIProviderConfig()
            self._persist_state()
        return self.public_state()

    def update_failover(
        self,
        *,
        auto_failover: bool | None = None,
        provider: str | None = None,
        direction: str | None = None,
        enabled: bool | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if auto_failover is not None:
                self._auto_failover = auto_failover
            if provider:
                key = provider.strip().lower()
                if key in self._connections:
                    if enabled is not None:
                        self._connections[key] = self._connections[key].model_copy(
                            update={"enabled": enabled}
                        )
                    if direction in ("up", "down"):
                        ordered = sorted(
                            self._connections.values(), key=lambda x: (x.priority, x.provider)
                        )
                        ids = [c.provider for c in ordered]
                        idx = ids.index(key)
                        swap_idx = idx - 1 if direction == "up" else idx + 1
                        if 0 <= swap_idx < len(ordered):
                            ordered[idx], ordered[swap_idx] = ordered[swap_idx], ordered[idx]
                        for pos, c in enumerate(ordered, start=1):
                            self._connections[c.provider] = c.model_copy(update={"priority": pos})
            self._persist_state()
        return self.public_state()

    def resolve_ollama_profile(self, *, force_refresh: bool = False) -> OllamaExecutionProfile | None:
        """Detect host hardware & installed Ollama models dynamically when adaptive mode is enabled."""
        if not self.is_ollama_optimized() or not self._ollama_settings.adaptive_hardware:
            return None
        return self._ollama_profiler.get_profile(
            self._config.base_url or "http://127.0.0.1:11434",
            requested_model=self._config.model,
            force_refresh=force_refresh,
        )

    def _effective_ollama_settings(self, cfg: AIProviderConfig) -> tuple[str, OllamaSettings, OllamaExecutionProfile | None]:
        if not self._ollama_settings.adaptive_hardware:
            return cfg.model, self._ollama_settings, None
        prof = self._ollama_profiler.get_profile(
            cfg.base_url or "http://127.0.0.1:11434",
            requested_model=cfg.model,
        )
        eff_model = prof.selected_model or cfg.model
        eff_settings = self._ollama_settings.model_copy(
            update={
                "num_ctx": prof.num_ctx,
                "num_predict_sql": prof.num_predict_sql,
                "num_predict_summary": prof.num_predict_summary,
                "max_context_tables": prof.max_context_tables,
                "max_context_chars": prof.max_context_chars,
                "connect_timeout": prof.connect_timeout,
                "read_timeout": prof.read_timeout,
                "keep_alive": prof.keep_alive,
            }
        )
        return eff_model, eff_settings, prof

    def _get_ollama_client(self, cfg: AIProviderConfig) -> OllamaNativeLLM:
        eff_model, eff_settings, prof = self._effective_ollama_settings(cfg)
        key = ((cfg.base_url or "http://127.0.0.1:11434").rstrip("/"), eff_model)
        num_thread = prof.num_thread if prof is not None else None
        with self._lock:
            existing = self._ollama_clients.get(key)
            if existing is not None:
                return existing
            client = OllamaNativeLLM(
                base_url=cfg.base_url or "http://127.0.0.1:11434",
                model=eff_model,
                settings=eff_settings,
                num_thread=num_thread,
            )
            self._ollama_clients[key] = client
            return client

    def _build_client_for(self, cfg: AIProviderConfig) -> LLMClientProtocol | None:
        if cfg.provider == "builtin":
            return None
        if cfg.provider == "ollama" and self._ollama_settings.optimize_enabled:
            return self._get_ollama_client(cfg)
        api_key = self._resolve_api_key(cfg)
        if cfg.provider == "anthropic":
            return AnthropicMessagesLLM(
                base_url=cfg.base_url or "https://api.anthropic.com/v1",
                model=cfg.model,
                api_key=api_key,
                temperature=cfg.temperature,
            )
        import hashlib

        key_digest = hashlib.sha256((api_key or "").encode("utf-8")).hexdigest()[:16]
        oa_key = (
            cfg.provider,
            cfg.base_url.rstrip("/"),
            cfg.model,
            key_digest,
            float(cfg.temperature),
        )
        with self._lock:
            existing_oa = self._openai_clients.get(oa_key)
            if existing_oa is not None:
                return existing_oa
            oa_client = OpenAICompatibleLLM(
                base_url=cfg.base_url,
                model=cfg.model,
                api_key=api_key,
                temperature=cfg.temperature,
            )
            self._openai_clients[oa_key] = oa_client
            return oa_client

    def complete_ollama_sql(
        self,
        prompt: str,
        *,
        system: str = "",
        json_schema: dict[str, Any] | None = None,
    ) -> tuple[str, OllamaCallMetrics]:
        """Single adaptive native Ollama ``/api/chat`` call for SQL planning."""
        client = self._get_ollama_client(self._config)
        reply, metrics = client.chat(
            prompt,
            system=system,
            response_format=json_schema,
            num_predict=client._settings.num_predict_sql,
        )
        with self._lock:
            self._last_errors.pop("ollama", None)
        return reply, metrics

    def complete_ollama_summary(
        self, prompt: str, *, system: str = ""
    ) -> tuple[str, str, str, list[str]]:
        """Adaptive native Ollama ``/api/chat`` call using summary ``num_predict`` budget."""
        cfg = self._config
        client = self._get_ollama_client(cfg)
        reply, _metrics = client.chat(
            prompt,
            system=system,
            num_predict=client._settings.num_predict_summary,
        )
        with self._lock:
            self._last_errors.pop("ollama", None)
        return reply, cfg.provider, client._model, []

    def build_provider(self) -> LLMClientProtocol | None:
        return self._build_client_for(self._config)

    def _failover_candidates(self) -> list[AIProviderConfig]:
        candidates: list[AIProviderConfig] = []
        seen: set[str] = set()
        if self._config.provider != "builtin":
            candidates.append(self._config)
            seen.add(self._config.provider)
        if self._auto_failover:
            for conn in sorted(self._connections.values(), key=lambda x: (x.priority, x.provider)):
                if not conn.enabled or conn.provider in seen or conn.provider == "builtin":
                    continue
                cfg = AIProviderConfig(
                    provider=conn.provider,
                    model=conn.model,
                    base_url=conn.base_url,
                    secret_ref_uri=conn.secret_ref_uri,
                    temperature=conn.temperature,
                    max_rows=conn.max_rows,
                )
                preset = PRESET_MAP.get(cfg.provider)
                if preset and preset.requires_key and not self._resolve_api_key(cfg):
                    continue
                candidates.append(cfg)
                seen.add(cfg.provider)
        return candidates

    def complete_with_failover(
        self, prompt: str, *, system: str = ""
    ) -> tuple[str, str, str, list[str]]:
        """Execute LLM call with automatic hot-swap failover on rate limits / 429 / 503 / quota."""
        candidates = self._failover_candidates()
        if not candidates:
            raise RuntimeError("No external AI provider configured.")

        events: list[str] = []
        last_exc: Exception | None = None
        for idx, cfg in enumerate(candidates):
            client = self._build_client_for(cfg)
            if client is None:
                continue
            try:
                reply = client.complete(prompt, system=system)
                with self._lock:
                    self._last_errors.pop(cfg.provider, None)
                    if idx > 0:
                        self._config = cfg
                        self._persist_state()
                return reply, cfg.provider, cfg.model, events
            except Exception as exc:
                last_exc = exc
                short = str(exc).replace("\n", " ")[:140]
                with self._lock:
                    self._last_errors[cfg.provider] = short
                has_next = idx + 1 < len(candidates)
                if self._auto_failover and is_limit_or_unavailable_error(exc) and has_next:
                    nxt = candidates[idx + 1]
                    events.append(
                        f"Auto-failover: '{cfg.provider}' ({cfg.model}) hit limit/error ({short}) "
                        f"→ switched to '{nxt.provider}' ({nxt.model})."
                    )
                    continue
                raise

        assert last_exc is not None
        raise last_exc

    def test_active(self) -> dict[str, Any]:
        cfg = self._config
        if cfg.provider == "builtin":
            return {
                "ok": True,
                "provider": "builtin",
                "model": cfg.model,
                "message": "Built-in deterministic planner is ready (no API key required).",
            }
        preset = PRESET_MAP.get(cfg.provider)
        if not cfg.base_url:
            return {"ok": False, "provider": cfg.provider, "model": cfg.model, "message": "Base URL is required."}
        api_key = self._resolve_api_key(cfg)
        if preset and preset.requires_key and not api_key:
            return {
                "ok": False,
                "provider": cfg.provider,
                "model": cfg.model,
                "message": f"No API key configured (set {preset.default_env_var} or paste a session-only key).",
            }
        try:
            client = self.build_provider()
            assert client is not None
            reply = client.complete("Respond with the single word OK.")
            return {
                "ok": True,
                "provider": cfg.provider,
                "model": cfg.model,
                "message": f"Provider responded: {reply.strip()[:80]}",
            }
        except Exception as exc:
            return {
                "ok": False,
                "provider": cfg.provider,
                "model": cfg.model,
                "message": f"Connection failed: {exc}",
            }

    def list_models(
        self,
        *,
        provider: str,
        base_url: str | None = None,
        secret_ref_uri: str | None = None,
        runtime_api_key: str | None = None,
    ) -> dict[str, Any]:
        """Fetch live available models from provider API, falling back to curated presets."""
        key = provider.strip().lower()
        preset = PRESET_MAP.get(key)
        if preset is None:
            raise ValueError(f"Unsupported AI provider '{provider}'.")

        fallback = list(preset.available_models)
        if key == "builtin":
            return {"provider": key, "models": fallback, "source": "preset", "message": "Built-in local planner."}

        effective_base = (base_url if base_url is not None and base_url.strip() else preset.default_base_url).rstrip("/")
        if not effective_base:
            return {
                "provider": key,
                "models": fallback,
                "source": "preset",
                "message": "Enter an API Base URL to fetch live models.",
            }
        effective_base = _validate_ai_base_url(effective_base, provider=key).rstrip("/")

        api_key = (runtime_api_key or "").strip() or None
        if not api_key:
            temp_cfg = AIProviderConfig(
                provider=key,
                model=preset.default_model,
                base_url=effective_base,
                secret_ref_uri=(secret_ref_uri or "none://").strip(),
            )
            api_key = self._resolve_api_key(temp_cfg)

        if preset.requires_key and not api_key:
            return {
                "provider": key,
                "models": fallback,
                "source": "preset",
                "message": f"Showing preset models (add {preset.default_env_var} or paste a key to load live list).",
            }

        url = f"{effective_base}/models"
        headers: dict[str, str] = {}
        if key == "anthropic":
            headers["x-api-key"] = api_key or ""
            headers["anthropic-version"] = "2023-06-01"
        elif api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        try:
            with httpx.Client(timeout=8.0) as client:
                resp = client.get(url, headers=headers)
                if resp.status_code >= 400:
                    extra = (
                        " Paste your unified freellmapi-... key from the FreeLLMAPI app."
                        if key == "freellmapi" and resp.status_code == 401
                        else ""
                    )
                    return {
                        "provider": key,
                        "models": fallback,
                        "source": "preset",
                        "message": f"Live list returned HTTP {resp.status_code}; showing preset models.{extra}",
                    }
                data = resp.json()
            raw_items = data.get("data", []) if isinstance(data, dict) else []
            live: list[str] = []
            seen: set[str] = set()
            for item in raw_items:
                mid = str(item.get("id", "")).strip() if isinstance(item, dict) else ""
                if mid.startswith("models/"):
                    mid = mid[len("models/") :]
                if mid and mid not in seen:
                    seen.add(mid)
                    live.append(mid)
            if not live:
                return {
                    "provider": key,
                    "models": fallback,
                    "source": "preset",
                    "message": "Provider returned no models; showing preset models.",
                }
            # Put curated defaults first when available, then remaining live models sorted
            ordered_head = [m for m in fallback if m in seen]
            if key == "freellmapi" and "auto" not in ordered_head:
                ordered_head.insert(0, "auto")
            ordered_tail = sorted(m for m in live if m not in ordered_head)
            combined = ordered_head + ordered_tail
            return {
                "provider": key,
                "models": combined,
                "source": "live",
                "message": f"Loaded {len(combined)} live model(s) from {preset.label}.",
            }
        except Exception as exc:
            return {
                "provider": key,
                "models": fallback,
                "source": "preset",
                "message": f"Could not reach live /models ({exc}); showing preset models.",
            }


@dataclass(frozen=True)
class LLMCallResult:
    content: str


class LLMClientProtocol(Protocol):
    def complete(self, prompt: str, *, system: str = "") -> str: ...


def _normalize_ollama_chat_url(base_url: str) -> str:
    """Normalize Ollama base URL (``/v1``, ``/api``, or host root) to native ``/api/chat``."""
    base = (base_url or "http://127.0.0.1:11434").strip().rstrip("/")
    for suffix in ("/v1/chat/completions", "/api/chat", "/v1", "/api"):
        if base.endswith(suffix):
            base = base[: -len(suffix)].rstrip("/")
            break
    return f"{base}/api/chat"


class OllamaNativeLLM:
    """Optimized native Ollama ``/api/chat`` adapter with persistent HTTP client reuse.

    Used ONLY when ``provider == 'ollama'`` and ``ollama_optimize_enabled=True``.
    """

    def __init__(
        self,
        *,
        base_url: str = "http://127.0.0.1:11434",
        model: str,
        settings: OllamaSettings | None = None,
        num_thread: int | None = None,
    ) -> None:
        self._url = _normalize_ollama_chat_url(base_url)
        self._model = model
        self._settings = settings or OllamaSettings()
        self._num_thread = num_thread
        self._client: httpx.Client | None = None
        self._lock = threading.Lock()
        self._think_unsupported = False
        self.last_metrics = OllamaCallMetrics()

    def _get_http_client(self) -> httpx.Client:
        with self._lock:
            if self._client is None or self._client.is_closed:
                timeout = httpx.Timeout(
                    connect=self._settings.connect_timeout,
                    read=self._settings.read_timeout,
                    write=self._settings.connect_timeout,
                    pool=self._settings.connect_timeout,
                )
                self._client = httpx.Client(timeout=timeout)
            return self._client

    def close(self) -> None:
        with self._lock:
            if self._client is not None and not self._client.is_closed:
                self._client.close()
            self._client = None

    def _check_prompt_budget(self, prompt: str, system: str) -> tuple[int, int]:
        prompt_chars = len(system) + len(prompt)
        est_tokens = max(1, prompt_chars // 4)
        # Keep room for num_predict inside num_ctx so Ollama never silently truncates schema/rules
        safe_limit = int(self._settings.num_ctx * 0.85)
        if est_tokens > safe_limit:
            raise RuntimeError(
                f"Ollama prompt is too large ({est_tokens} est. tokens > safe limit {safe_limit} "
                f"for num_ctx={self._settings.num_ctx}). Reduce context tables or increase UDB_OLLAMA_NUM_CTX."
            )
        return prompt_chars, est_tokens

    def _post_chat(self, payload: dict[str, Any]) -> httpx.Response:
        client = self._get_http_client()
        try:
            return client.post(self._url, json=payload)
        except httpx.ConnectError as exc:
            raise RuntimeError(
                f"Ollama server is unavailable at {self._url}. Ensure Ollama is running (e.g. `ollama serve`)."
            ) from exc
        except httpx.TimeoutException as exc:
            raise RuntimeError(
                f"Ollama request timed out after {self._settings.read_timeout:.0f}s for model '{self._model}'."
            ) from exc
        except httpx.HTTPError as exc:
            raise RuntimeError(f"Ollama connection error: {exc}") from exc

    def chat(
        self,
        prompt: str,
        *,
        system: str = "",
        response_format: dict[str, Any] | None = None,
        num_predict: int | None = None,
    ) -> tuple[str, OllamaCallMetrics]:
        prompt_chars, est_tokens = self._check_prompt_budget(prompt, system)
        messages: list[dict[str, str]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})

        options: dict[str, Any] = {
            "temperature": 0.0,
            "num_ctx": self._settings.num_ctx,
            "num_predict": int(num_predict or self._settings.num_predict_sql),
        }
        if self._num_thread is not None and self._num_thread >= 1:
            options["num_thread"] = self._num_thread
        body: dict[str, Any] = {
            "model": self._model,
            "messages": messages,
            "stream": False,
            "keep_alive": self._settings.keep_alive,
            "options": options,
        }
        if response_format is not None:
            body["format"] = response_format

        send_think = self._settings.disable_thinking and not self._think_unsupported
        if send_think:
            body["think"] = False

        fallback_used = False
        resp = self._post_chat(body)
        if resp.status_code == 400 and send_think and "think" in resp.text.lower():
            # Model/server version does not support `think` option -> remember and retry once without it
            with self._lock:
                self._think_unsupported = True
            body.pop("think", None)
            fallback_used = True
            resp = self._post_chat(body)

        if resp.status_code == 404:
            raise RuntimeError(
                f"Ollama model '{self._model}' not found at {self._url}. Pull it with: ollama pull {self._model}"
            )
        if resp.status_code >= 400:
            detail = resp.text[:400]
            try:
                err_obj = resp.json().get("error")
                if err_obj:
                    detail = str(err_obj)
            except Exception:
                pass
            raise RuntimeError(f"Ollama HTTP {resp.status_code} from '{self._model}': {detail}")

        try:
            data = resp.json()
        except Exception as exc:
            raise RuntimeError(f"Ollama returned invalid JSON response: {exc}") from exc

        msg = data.get("message") if isinstance(data, dict) else None
        content = str(msg.get("content", "")) if isinstance(msg, dict) else ""

        def _ns_to_ms(raw_ns: Any) -> float:
            try:
                return round(float(raw_ns) / 1_000_000.0, 2)
            except Exception:
                return 0.0

        metrics = OllamaCallMetrics(
            load_duration_ms=_ns_to_ms(data.get("load_duration")),
            prompt_eval_duration_ms=_ns_to_ms(data.get("prompt_eval_duration")),
            eval_duration_ms=_ns_to_ms(data.get("eval_duration")),
            total_duration_ms=_ns_to_ms(data.get("total_duration")),
            prompt_eval_count=int(data.get("prompt_eval_count") or 0),
            eval_count=int(data.get("eval_count") or 0),
            prompt_chars=prompt_chars,
            estimated_prompt_tokens=est_tokens,
            thinking_fallback_used=fallback_used,
        )
        self.last_metrics = metrics
        return content, metrics

    def complete(self, prompt: str, *, system: str = "") -> str:
        content, _metrics = self.chat(
            prompt,
            system=system,
            num_predict=self._settings.num_predict_summary,
        )
        return content


class OpenAICompatibleLLM:
    """Minimal httpx client for OpenAI-compatible Chat Completions endpoints."""

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str | None = None,
        temperature: float = 0.0,
        timeout: float = 45.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._api_key = api_key
        self._temperature = temperature
        self._timeout = timeout
        self.last_usage: dict[str, int] | None = None
        self._client_lock = threading.Lock()
        self._client: httpx.Client | None = None

    def _get_client(self) -> httpx.Client:
        with self._client_lock:
            if self._client is None or self._client.is_closed:
                self._client = httpx.Client(
                    timeout=httpx.Timeout(
                        connect=5.0,
                        read=self._timeout,
                        write=15.0,
                        pool=10.0,
                    ),
                    limits=httpx.Limits(max_keepalive_connections=16, max_connections=32),
                )
            return self._client

    def close(self) -> None:
        with self._client_lock:
            if self._client is not None and not self._client.is_closed:
                self._client.close()
            self._client = None

    def complete(self, prompt: str, *, system: str = "") -> str:
        url = f"{self._base_url}/chat/completions"
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        messages: list[dict[str, str]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        body = {
            "model": self._model,
            "temperature": self._temperature,
            "messages": messages,
        }
        client = self._get_client()
        resp = client.post(url, headers=headers, json=body)
        if resp.status_code >= 400:
            detail = resp.text[:400]
            try:
                err_obj = resp.json().get("error")
                if isinstance(err_obj, dict) and err_obj.get("message"):
                    detail = str(err_obj["message"])
                elif isinstance(err_obj, str):
                    detail = err_obj
            except Exception:
                pass
            raise RuntimeError(f"HTTP {resp.status_code} from {self._model}: {detail}")
        data = resp.json()
        raw_usage = data.get("usage")
        if isinstance(raw_usage, dict):
            self.last_usage = {
                "prompt_tokens": int(raw_usage.get("prompt_tokens") or 0),
                "completion_tokens": int(raw_usage.get("completion_tokens") or 0),
                "total_tokens": int(raw_usage.get("total_tokens") or 0),
            }
        else:
            self.last_usage = None
        return str(data["choices"][0]["message"]["content"])


class AnthropicMessagesLLM:
    """Minimal httpx client for Anthropic's native ``/v1/messages`` API."""

    def __init__(
        self,
        *,
        base_url: str = "https://api.anthropic.com/v1",
        model: str,
        api_key: str | None = None,
        temperature: float = 0.0,
        timeout: float = 45.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._api_key = api_key or ""
        self._temperature = temperature
        self._timeout = timeout
        self.last_usage: dict[str, int] | None = None

    def complete(self, prompt: str, *, system: str = "") -> str:
        url = f"{self._base_url}/messages"
        headers = {
            "Content-Type": "application/json",
            "x-api-key": self._api_key,
            "anthropic-version": "2023-06-01",
        }
        body: dict[str, Any] = {
            "model": self._model,
            "max_tokens": 1024,
            "temperature": self._temperature,
            "messages": [{"role": "user", "content": prompt}],
        }
        if system:
            body["system"] = system
        with httpx.Client(timeout=self._timeout) as client:
            resp = client.post(url, headers=headers, json=body)
            if resp.status_code >= 400:
                detail = resp.text[:400]
                try:
                    err_obj = resp.json().get("error")
                    if isinstance(err_obj, dict) and err_obj.get("message"):
                        detail = str(err_obj["message"])
                except Exception:
                    pass
                raise RuntimeError(f"HTTP {resp.status_code} from {self._model}: {detail}")
            data = resp.json()
        raw_usage = data.get("usage")
        if isinstance(raw_usage, dict):
            pt = int(raw_usage.get("input_tokens") or 0)
            ct = int(raw_usage.get("output_tokens") or 0)
            self.last_usage = {
                "prompt_tokens": pt,
                "completion_tokens": ct,
                "total_tokens": pt + ct,
            }
        else:
            self.last_usage = None
        return str(data["content"][0]["text"])
