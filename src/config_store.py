from __future__ import annotations

import importlib.util
import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from platform_utils import app_dir, default_claude_path, default_claude_settings_path, default_codex_auth_path, default_codex_config_path, portable_claude_path, portable_codex_auth_path, portable_codex_config_path, portable_settings_path
from safe_io import atomic_write_text

APP_NAME = "SHTUClaudeProxy"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8082
# WHY: 单个请求体上限。内嵌图片 (base64 data URL) 很容易超过 10 MB,
# 历史上写死 10 MB 会直接 413。默认放宽到 30 MB。
DEFAULT_MAX_REQUEST_BODY_BYTES = 30 * 1024 * 1024  # 30 MB
DEFAULT_RESPONSES_URL = "https://genaiapi.shanghaitech.edu.cn/api/v1/response"
DEFAULT_CHAT_COMPLETIONS_URL = "https://genaiapi.shanghaitech.edu.cn/api/v1/start"
DEFAULT_UPSTREAM_URL = DEFAULT_RESPONSES_URL
DEFAULT_API_FORMAT = "responses"
DEFAULT_MODEL_ID = "GPT-5.5"
DEFAULT_PLUGIN_DIR = "plugins"


class ConfigError(Exception):
    """配置错误（如模型路由名重复）。启动时应中止，避免静默丢弃/遮蔽模型。"""
CODEX_SANDBOX_MODES = ("read-only", "workspace-write", "danger-full-access")
DEFAULT_CODEX_SANDBOX_MODE = "danger-full-access"
CODEX_APPROVAL_POLICIES = ("never", "on-failure", "untrusted", "on-request")
DEFAULT_CODEX_APPROVAL_POLICY = "never"
CODEX_PERSONALITIES = ("pragmatic", "friendly", "precise")
DEFAULT_CODEX_PERSONALITY = "pragmatic"
CODEX_REASONING_EFFORTS = ("low", "medium", "high")
DEFAULT_CODEX_REASONING_EFFORT = "high"
MODEL_ENV_KEYS = (
    "ANTHROPIC_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_REASONING_MODEL",
)

# Anthropic-compatible model aliases for Claude Code Desktop discovery.
# Claude Code Desktop filters /v1/models by model ID: it rejects names matching
# known non-Anthropic providers (glm, gpt, deepseek, qwen, etc.) and only accepts
# names containing claude/sonnet/opus/haiku. These aliases let the proxy advertise
# models that pass Claude Code Desktop's filter, while routing them to the real
# upstream models configured in model_env.
CLAUDE_MODEL_ALIASES: Dict[str, str] = {
    "claude-sonnet-4-20250514": "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "claude-sonnet-4": "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "claude-opus-4-20250514": "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "claude-opus-4": "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "claude-haiku-3-20240307": "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "claude-haiku-3": "ANTHROPIC_DEFAULT_HAIKU_MODEL",
}


def resolve_claude_alias(model_id: str) -> Optional[str]:
    """Resolve a Claude-style model alias to the real model_id via model_env mapping.

    Returns None if the model_id is not a known alias."""
    env_key = CLAUDE_MODEL_ALIASES.get(model_id)
    if env_key:
        return env_key
    stripped = strip_model_date_suffix(model_id)
    if stripped != model_id:
        env_key = CLAUDE_MODEL_ALIASES.get(stripped)
        if env_key:
            return env_key
    return None



def strip_model_date_suffix(model_id: str) -> str:
    prefix, separator, suffix = model_id.rpartition("-")
    if separator and len(suffix) == 8 and suffix.isdigit():
        return prefix
    return model_id


def _int_from_config(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return default
    return default


def _float_from_config(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return default
    return default


def bool_from_config(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    return bool(value)


@dataclass
class ModelConfig:
    name: str
    model_id: str
    base_url: str
    api_key: str
    upstream_model: str
    api_format: str
    supports_image: bool = False
    supports_audio: bool = False
    supports_video: bool = False
    stream_bridge: bool = False
    max_context_tokens: int = 0  # 0 means unknown/use global default
    supports_reasoning: bool = False
    enable_thinking: bool = False  # Send chat_template_kwargs: {enable_thinking: true} to upstream for vLLM models
    # WHY: 部分模型 (实测 glm-chat) 在多步工具调用链的收尾步会概率性返回
    # “只有 reasoning, 既无 output_text 也无 function_call”的空回合, 客户端
    # 表现为“模型说要做什么但工具没执行 / 输出中断”。0 = 不重试 (旧行为)。
    empty_turn_retries: int = 1
    upstream_max_concurrency: int = 1
    rate_limit_max_retries: int = 3
    rate_limit_base_delay: float = 1.0
    rate_limit_max_delay: float = 20.0

    def __post_init__(self):
        # WHY: enable_thinking implies the model returns reasoning_content,
        # so the proxy must also know to handle it as thinking blocks.
        if self.enable_thinking:
            self.supports_reasoning = True
        # WHY: 统一配置只需 `name` + `upstream_model` 两个字段；`model_id` 作为
        # 本地路由键由 `name` 派生（客户端在请求体 model 里填的就是 name）。
        if not self.model_id:
            self.model_id = self.name

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ModelConfig":
        # 统一 schema: name = 本地路由名, upstream_model = 上游真实模型名.
        # 兼容旧配置: 仅写 model_id 时, name 与 upstream_model 均回退到它;
        # 同时写了 model_id 与 name 时以 name 为路由名, upstream_model 回退到 model_id.
        raw_name = data.get("name")
        raw_model_id = data.get("model_id") or data.get("id")
        name = str(raw_name or raw_model_id or DEFAULT_MODEL_ID).strip()
        model_id = name  # 派生: 与 name 保持一致
        upstream_model = str(data.get("upstream_model") or raw_model_id or name).strip()
        legacy_multimodal = bool_from_config(data.get("supports_multimodal"), default_supports_image(name, upstream_model))
        return cls(
            name=name,
            model_id=model_id,
            base_url=str(data.get("base_url") or DEFAULT_UPSTREAM_URL).strip(),
            api_key=str(data.get("api_key") or "").strip(),
            upstream_model=upstream_model,
            api_format=str(data.get("api_format") or DEFAULT_API_FORMAT).strip(),
            supports_image=bool_from_config(data.get("supports_image"), legacy_multimodal),
            supports_audio=bool_from_config(data.get("supports_audio"), False),
            supports_video=bool_from_config(data.get("supports_video"), False),
            stream_bridge=bool_from_config(data.get("stream_bridge"), "qwen" in f"{model_id} {upstream_model}".lower()),
            max_context_tokens=int(data.get("max_context_tokens") or data.get("max_tokens") or default_max_context_tokens(model_id, upstream_model)),
            supports_reasoning=bool_from_config(data.get("supports_reasoning"), default_supports_reasoning(model_id, upstream_model)),
            enable_thinking=bool_from_config(data.get("enable_thinking"), "deepseek" in f"{model_id} {upstream_model}".lower() or "glm" in f"{model_id} {upstream_model}".lower()),
            empty_turn_retries=max(0, _int_from_config(data.get("empty_turn_retries"), 1)),
            upstream_max_concurrency=max(1, _int_from_config(data.get("upstream_max_concurrency"), 1)),
            rate_limit_max_retries=min(10, max(0, _int_from_config(data.get("rate_limit_max_retries"), 3))),
            rate_limit_base_delay=max(0.0, _float_from_config(data.get("rate_limit_base_delay"), 1.0)),
            rate_limit_max_delay=max(0.0, _float_from_config(data.get("rate_limit_max_delay"), 20.0)),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "upstream_model": self.upstream_model,
            "base_url": self.base_url,
            "api_key": self.api_key,
            "api_format": self.api_format,
            "supports_image": self.supports_image,
            "supports_audio": self.supports_audio,
            "supports_video": self.supports_video,
            "stream_bridge": self.stream_bridge,
            "max_context_tokens": self.max_context_tokens,
            "supports_reasoning": self.supports_reasoning,
            "enable_thinking": self.enable_thinking,
            "empty_turn_retries": self.empty_turn_retries,
            "upstream_max_concurrency": self.upstream_max_concurrency,
            "rate_limit_max_retries": self.rate_limit_max_retries,
            "rate_limit_base_delay": self.rate_limit_base_delay,
            "rate_limit_max_delay": self.rate_limit_max_delay,
        }


@dataclass
class PluginConfig:
    """External HTTP route plugin loaded from a Python module.

    `module` must expose `routes()` returning a list of RoutePlugin objects.
    A route plugin may be a class with:
      - `method`: "GET", "POST", or list/tuple
      - `paths`: a path or list of paths
      - `handle(handler, config, plugin)`: return True when handled.

    A plugin module may additionally expose `configure(options: dict) -> None`,
    called once at load time so deployment-specific values (paths, limits) live
    in config.json instead of being hardcoded in the plugin source.
    """
    enabled: bool = True
    module: str = ""
    name: str = ""
    timeout: int = 600
    options: Optional[Dict[str, Any]] = None

    def __post_init__(self) -> None:
        if self.options is None:
            self.options = {}

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "PluginConfig":
        raw_options = data.get("options")
        if raw_options is None:
            raw_options = data.get("settings")
        return cls(
            enabled=bool(data.get("enabled", True)),
            module=str(data.get("module") or data.get("path") or "").strip(),
            name=str(data.get("name") or "").strip(),
            timeout=int(data.get("timeout") or 600),
            options=dict(raw_options) if isinstance(raw_options, dict) else {},
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "module": self.module,
            **({"name": self.name} if self.name else {}),
            "timeout": self.timeout,
            **({"options": self.options} if self.options else {}),
        }


def default_supports_image(model_id: Any, upstream_model: Any = None) -> bool:
    model_text = f"{model_id or ''} {upstream_model or ''}".lower()
    # WHY: glm-chat is the campus route name for the multimodal GLM 5.3 Flash
    # backend, so it must default to image-capable instead of degrading images.
    return "gpt-5.5" in model_text or "qwen-instruct" in model_text or "glm-chat" in model_text or "glm-5.3-flash" in model_text


def default_supports_reasoning(model_id: Any, upstream_model: Any = None) -> bool:
    model_text = f"{model_id or '' } {upstream_model or '' }".lower()
    return "deepseek" in model_text or "glm" in model_text or "qwen" in model_text or "gpt-5.5" in model_text


def default_max_context_tokens(model_id: Any, upstream_model: Any = None) -> int:
    model_text = f"{model_id or ''} {upstream_model or ''}".lower()
    if "gpt-5.5" in model_text:
        return 400000
    if "deepseek-chat" in model_text:
        return 192000
    if "deepseek-pro" in model_text:
        return 128000
    if "glm" in model_text:
        return 200000
    if "qwen" in model_text:
        return 131072
    return 0


@dataclass
class AppConfig:
    host: str
    port: int
    default_model_id: str
    codex_model_id: str
    codex_sandbox_mode: str
    codex_approval_policy: str
    codex_personality: str
    codex_reasoning_effort: str
    model_env: Dict[str, str]
    timeout: int
    max_request_body_bytes: int
    claude_path: str
    claude_settings_path: str
    codex_config_path: str
    codex_auth_path: str
    default_stream: bool
    tool_result_visible_fallback: bool
    diagnostic_logging: bool
    update_check_enabled: bool
    update_check_interval_hours: int
    update_include_prerelease: bool
    update_auto_download: bool
    auth_key: str
    log_level: int
    ssl_cert: str
    ssl_key: str
    allowed_ips: List[str]
    denied_ips: List[str]
    plugin_dir: str
    plugins: List[Any]
    models: List[ModelConfig]

    @classmethod
    def default(cls) -> "AppConfig":
        result = cls(
            host=DEFAULT_HOST,
            port=DEFAULT_PORT,
            default_model_id=DEFAULT_MODEL_ID,
            codex_model_id=DEFAULT_MODEL_ID,
            codex_sandbox_mode=DEFAULT_CODEX_SANDBOX_MODE,
            codex_approval_policy=DEFAULT_CODEX_APPROVAL_POLICY,
            codex_personality=DEFAULT_CODEX_PERSONALITY,
            codex_reasoning_effort=DEFAULT_CODEX_REASONING_EFFORT,
            model_env={key: "" for key in MODEL_ENV_KEYS},
            timeout=300,
            max_request_body_bytes=DEFAULT_MAX_REQUEST_BODY_BYTES,
            claude_path=default_claude_path(),
            claude_settings_path=default_claude_settings_path(),
            codex_config_path=default_codex_config_path(),
            codex_auth_path=default_codex_auth_path(),
            default_stream=True,
            tool_result_visible_fallback=True,
            diagnostic_logging=False,
            update_check_enabled=True,
            update_check_interval_hours=24,
            update_include_prerelease=False,
            update_auto_download=False,
            auth_key="",
            log_level=-1,  # -1 表示未配置, 使用环境变量或默认值 2
            ssl_cert="",
            ssl_key="",
            allowed_ips=[],
            denied_ips=[],
            plugin_dir=DEFAULT_PLUGIN_DIR,
            plugins=[],
            models=[
                ModelConfig(
                    name=DEFAULT_MODEL_ID,
                    model_id=DEFAULT_MODEL_ID,
                    base_url=DEFAULT_UPSTREAM_URL,
                    api_key="",
                    upstream_model=DEFAULT_MODEL_ID,
                    api_format=DEFAULT_API_FORMAT,
                    supports_image=True,
                )
            ],
        )
        result._loaded_at = time.time()
        return result

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AppConfig":
        default = cls.default()
        models = [ModelConfig.from_dict(item) for item in data.get("models", []) if isinstance(item, dict)]
        default_model_id = str(data.get("default_model_id") or (models[0].model_id if models else default.default_model_id)).strip()
        codex_model_id = str(data.get("codex_model_id") or default_model_id).strip()
        codex_sandbox_mode = str(data.get("codex_sandbox_mode") or default.codex_sandbox_mode).strip()
        if codex_sandbox_mode not in CODEX_SANDBOX_MODES:
            codex_sandbox_mode = default.codex_sandbox_mode
        codex_approval_policy = str(data.get("codex_approval_policy") or default.codex_approval_policy).strip()
        if codex_approval_policy not in CODEX_APPROVAL_POLICIES:
            codex_approval_policy = default.codex_approval_policy
        codex_personality = str(data.get("codex_personality") or default.codex_personality).strip()
        if codex_personality not in CODEX_PERSONALITIES:
            codex_personality = default.codex_personality
        codex_reasoning_effort = str(data.get("codex_reasoning_effort") or default.codex_reasoning_effort).strip()
        if codex_reasoning_effort not in CODEX_REASONING_EFFORTS:
            codex_reasoning_effort = default.codex_reasoning_effort
        raw_model_env = data.get("model_env") if isinstance(data.get("model_env"), dict) else {}
        # 未显式配置的键留空，不要 fallback 到 default_model_id：
        # 否则 /v1/models 会把每个 Claude 别名都指向第一个模型，刷出一堆并不存在的 claude 模型；
        # find_model 侧空值会被跳过，路由行为不变。
        model_env = {
            key: str(raw_model_env.get(key) or "").strip()
            for key in MODEL_ENV_KEYS
        }
        plugins = [PluginConfig.from_dict(item) for item in data.get("plugins", []) if isinstance(item, dict)]
        result = cls(
            host=str(data.get("host") or default.host).strip(),
            port=int(data.get("port") or default.port),
            default_model_id=default_model_id,
            codex_model_id=codex_model_id,
            codex_sandbox_mode=codex_sandbox_mode,
            codex_approval_policy=codex_approval_policy,
            codex_personality=codex_personality,
            codex_reasoning_effort=codex_reasoning_effort,
            model_env=model_env,
            timeout=int(data.get("timeout") or default.timeout),
            # 下限 1 KB: 配置写错 (0 / 负数 / 垃圾字符串) 不应该把所有请求都打回 413
            max_request_body_bytes=max(1024, _int_from_config(
                data.get("max_request_body_bytes"), default.max_request_body_bytes
            )),
            claude_path=portable_claude_path(str(data.get("claude_path") or default.claude_path)),
            claude_settings_path=portable_settings_path(str(data.get("claude_settings_path") or default.claude_settings_path)),
            codex_config_path=portable_codex_config_path(str(data.get("codex_config_path") or default.codex_config_path)),
            codex_auth_path=portable_codex_auth_path(str(data.get("codex_auth_path") or default.codex_auth_path)),
            default_stream=bool(data.get("default_stream", default.default_stream)),
            tool_result_visible_fallback=bool_from_config(
                data.get("tool_result_visible_fallback"),
                default.tool_result_visible_fallback,
            ),
            diagnostic_logging=bool(data.get("diagnostic_logging", default.diagnostic_logging)),
            update_check_enabled=bool(data.get("update_check_enabled", default.update_check_enabled)),
            update_check_interval_hours=int(data.get("update_check_interval_hours", default.update_check_interval_hours)),
            update_include_prerelease=bool(data.get("update_include_prerelease", default.update_include_prerelease)),
            update_auto_download=bool(data.get("update_auto_download", default.update_auto_download)),
            auth_key=str(data.get("auth_key") or "").strip(),
            log_level=int(data.get("log_level") if data.get("log_level") is not None else -1),
            ssl_cert=str(data.get("ssl_cert") or "").strip(),
            ssl_key=str(data.get("ssl_key") or "").strip(),
            allowed_ips=[str(ip).strip() for ip in data.get("allowed_ips", []) if str(ip).strip()],
            denied_ips=[str(ip).strip() for ip in data.get("denied_ips", []) if str(ip).strip()],
            plugin_dir=str(data.get("plugin_dir") or default.plugin_dir).strip() or DEFAULT_PLUGIN_DIR,
            plugins=plugins,
            models=models or default.models,
        )
        result._loaded_at = time.time()
        return result

    def to_dict(self) -> Dict[str, Any]:
        return {
            "host": self.host,
            "port": self.port,
            "default_model_id": self.default_model_id,
            "codex_model_id": self.codex_model_id,
            "codex_sandbox_mode": self.codex_sandbox_mode,
            "codex_approval_policy": self.codex_approval_policy,
            "codex_personality": self.codex_personality,
            "codex_reasoning_effort": self.codex_reasoning_effort,
            "model_env": self.model_env,
            "timeout": self.timeout,
            "max_request_body_bytes": self.max_request_body_bytes,
            "claude_path": self.claude_path,
            "claude_settings_path": self.claude_settings_path,
            "codex_config_path": self.codex_config_path,
            "codex_auth_path": self.codex_auth_path,
            "default_stream": self.default_stream,
            "tool_result_visible_fallback": self.tool_result_visible_fallback,
            "diagnostic_logging": self.diagnostic_logging,
            "update_check_enabled": self.update_check_enabled,
            "update_check_interval_hours": self.update_check_interval_hours,
            "update_include_prerelease": self.update_include_prerelease,
            "update_auto_download": self.update_auto_download,
            "auth_key": self.auth_key,
            "log_level": self.log_level,
            "ssl_cert": self.ssl_cert,
            "ssl_key": self.ssl_key,
            "allowed_ips": self.allowed_ips,
            "denied_ips": self.denied_ips,
            "plugin_dir": self.plugin_dir,
            "plugins": [plugin.to_dict() for plugin in self.plugins if hasattr(plugin, "to_dict")],
            "models": [model.to_dict() for model in self.models],
        }

    def find_model(self, requested_model: Optional[str]) -> ModelConfig:
        # Resolve Claude-style aliases (e.g. claude-sonnet-4-20250514) to model_env keys
        alias_env_key = resolve_claude_alias(requested_model) if requested_model else None
        alias_resolved = self.model_env.get(alias_env_key) if alias_env_key else None
        for candidate in (requested_model, alias_resolved, self.default_model_id):
            if not candidate:
                continue
            candidates = [candidate]
            normalized = strip_model_date_suffix(candidate)
            if normalized != candidate:
                candidates.append(normalized)
            for model_candidate in candidates:
                for model in self.models:
                    if model_candidate in (model.model_id, model.name):
                        return model
            for model_candidate in candidates:
                for model in self.models:
                    if model_candidate == model.upstream_model:
                        return model
        return self.models[0]


def config_path() -> Path:
    env_path = os.getenv("CLAUDE_RESPONSES_PROXY_CONFIG")
    if env_path:
        return Path(env_path)
    return app_dir() / "config.json"


def seed_builtin_model_routes(config: AppConfig) -> AppConfig:
    existing = {m.model_id for m in config.models}
    routes = [
        ("deepseek-pro", DEFAULT_CHAT_COMPLETIONS_URL, "chat_completions"),
        ("GPT-5.5", DEFAULT_RESPONSES_URL, "responses"),
        ("glm-chat", DEFAULT_CHAT_COMPLETIONS_URL, "chat_completions"),
        ("deepseek-chat", DEFAULT_CHAT_COMPLETIONS_URL, "chat_completions"),
        ("qwen-instruct", DEFAULT_CHAT_COMPLETIONS_URL, "chat_completions"),
    ]
    for model_id, base_url, api_format in routes:
        if model_id in existing:
            continue
        config.models.append(ModelConfig(
            name=model_id,
            model_id=model_id,
            base_url=base_url,
            api_key="",
            upstream_model=model_id,
            api_format=api_format,
            supports_image=default_supports_image(model_id, model_id),
        ))
    model_ids = {model.model_id for model in config.models}
    if config.codex_model_id not in model_ids:
        config.codex_model_id = config.default_model_id if config.default_model_id in model_ids else config.models[0].model_id
    return config


def ensure_unique_model_ids(config: AppConfig) -> None:
    """校验模型路由名唯一。

    name（内部即 model_id）是 find_model 的路由键，重复时只会命中第一个、
    其余被静默遮蔽。此处直接抛 ConfigError，由调用方决定中止启动。
    """
    seen: Dict[str, int] = {}
    for index, model in enumerate(config.models, start=1):
        key = model.model_id
        if key in seen:
            raise ConfigError(
                f"Duplicate model name/model_id '{key}': "
                f"models #{seen[key]} and #{index} conflict. "
                f"每个模型的 name（即内部 model_id）必须唯一，否则后者会被静默遮蔽。"
            )
        seen[key] = index


def load_config(path: Optional[Path] = None) -> AppConfig:
    target = path or config_path()
    if not target.exists():
        config = AppConfig.default()
        seed_builtin_model_routes(config)
        save_config(config, target)
        return config
    try:
        config = AppConfig.from_dict(json.loads(target.read_text(encoding="utf-8-sig")))
    except Exception:
        return seed_builtin_model_routes(AppConfig.default())
    # 注意: 校验放在 try 之外，重复路由名不会被上面的 noexcept 回退吞掉。
    ensure_unique_model_ids(config)
    return config


def save_config(config: AppConfig, path: Optional[Path] = None) -> None:
    target = path or config_path()
    payload = json.dumps(config.to_dict(), ensure_ascii=False, indent=2)
    atomic_write_text(target, payload, validate=lambda text: json.loads(text))
