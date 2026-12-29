"""AI 接入配置（规格 5.1/5.2/5.3，含 CFG-14…19）。

默认值取向：`enabled=false`、`protocol=None`、`api_url=None` —— 不预设任何服务商，
必须由用户显式选择协议与端点（用户决定）。密钥只接受环境变量名（SEC-05）。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, replace
from urllib.parse import urlparse

from ..core.enums import AiProtocol, StructuredMode, VisionTask

#: 由 codec 负责、禁止被 custom_headers 覆盖的头（CFG-16）
RESERVED_HEADERS = {
    "authorization",
    "x-api-key",
    "content-type",
    "content-length",
    "anthropic-version",
}

#: 允许明文 http 的本地回环主机（SEC-06）
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]", "0.0.0.0"}

#: 疑似把密钥字面量写进配置的启发式（CFG-15）
_SECRET_LITERAL = re.compile(r"^(sk-|xai-|claude-|Bearer\s|AIza)|^[A-Za-z0-9_\-]{32,}$")


class ConfigError(ValueError):
    """配置错误，携带 CFG 编号，处理前即失败（需求 11.1）。"""

    def __init__(self, rule: str, message: str):
        super().__init__(f"[{rule}] {message}")
        self.rule = rule
        self.message = message


@dataclass(frozen=True, slots=True)
class ImageConfig:
    image_format: str = "png"
    grayscale: bool = True
    max_long_edge_px: int = 2000
    render_dpi: int = 200
    retry_dpi: int = 300
    max_pixels_per_page: int = 25_000_000
    jpeg_quality: int = 85

    def to_json(self) -> dict:
        return {
            "image_format": self.image_format,
            "grayscale": self.grayscale,
            "max_long_edge_px": self.max_long_edge_px,
            "render_dpi": self.render_dpi,
            "retry_dpi": self.retry_dpi,
            "max_pixels_per_page": self.max_pixels_per_page,
            "jpeg_quality": self.jpeg_quality,
        }


@dataclass(frozen=True, slots=True)
class ProviderConfig:
    """单个 AI 服务端点。`protocol` 与 `api_url` 默认为空，必须显式配置。"""

    name: str
    enabled: bool = False
    protocol: AiProtocol | None = None
    api_url: str | None = None
    api_key_env: str | None = None
    model: str | None = None
    custom_headers: dict[str, str] = field(default_factory=dict)
    extra_body: dict = field(default_factory=dict)
    timeout_seconds: float = 60.0
    max_retries: int = 2
    backoff_seconds: tuple[float, ...] = (1.0, 4.0)
    max_requests_per_minute: int | None = 20
    prompt_version: str = "1"
    structured_output: StructuredMode = StructuredMode.AUTO
    image: ImageConfig = field(default_factory=ImageConfig)
    anthropic_version: str = "2023-06-01"
    max_output_tokens: int = 4096
    temperature: float | None = 0.0

    # ---------------------------------------------------------------- 派生属性
    @property
    def is_loopback(self) -> bool:
        if not self.api_url:
            return False
        host = (urlparse(self.api_url).hostname or "").lower()
        return host in LOOPBACK_HOSTS

    def api_key(self) -> str | None:
        """从环境变量读取密钥；配置里永远不存明文（SEC-05）。"""
        if not self.api_key_env:
            return None
        return os.environ.get(self.api_key_env) or None

    def to_json(self) -> dict:
        """脱敏快照：只输出环境变量**名**，不输出值（需求 11.1）。"""
        return {
            "name": self.name,
            "enabled": self.enabled,
            "protocol": self.protocol.value if self.protocol else None,
            "api_url": self.api_url,
            "api_key_env": self.api_key_env,
            "api_key_present": bool(self.api_key()),
            "model": self.model,
            "custom_header_keys": sorted(self.custom_headers),
            "timeout_seconds": self.timeout_seconds,
            "max_retries": self.max_retries,
            "max_requests_per_minute": self.max_requests_per_minute,
            "prompt_version": self.prompt_version,
            "structured_output": self.structured_output.value,
            "image": self.image.to_json(),
            "max_output_tokens": self.max_output_tokens,
        }


@dataclass(frozen=True, slots=True)
class BudgetConfig:
    max_calls_per_book: int | None = 20
    max_calls_per_run: int | None = 200
    max_tokens_per_book: int | None = 200_000
    max_tokens_per_run: int | None = None

    def to_json(self) -> dict:
        return {
            "max_calls_per_book": self.max_calls_per_book,
            "max_calls_per_run": self.max_calls_per_run,
            "max_tokens_per_book": self.max_tokens_per_book,
            "max_tokens_per_run": self.max_tokens_per_run,
        }


@dataclass(frozen=True, slots=True)
class AiConfig:
    enabled: bool = False
    allow_remote_images: bool = False
    providers: tuple[ProviderConfig, ...] = ()
    routes: dict[str, str | None] = field(default_factory=dict)
    budget: BudgetConfig = field(default_factory=BudgetConfig)
    offline: bool = False  # 由 --offline 注入

    # ---------------------------------------------------------------- 查询
    def provider(self, name: str) -> ProviderConfig | None:
        for p in self.providers:
            if p.name == name:
                return p
        return None

    def provider_for(self, task: str) -> ProviderConfig | None:
        """任务路由；未启用/未配置时返回 None（调用方据此降级而不是报错）。"""
        if not self.enabled:
            return None
        name = self.routes.get(task)
        if not name:
            return None
        prov = self.provider(name)
        if prov is None or not prov.enabled:
            return None
        if self.offline and not prov.is_loopback:
            return None
        return prov

    def active_tasks(self) -> list[str]:
        return sorted(t for t in self.routes if self.provider_for(t))

    def to_json(self) -> dict:
        return {
            "enabled": self.enabled,
            "allow_remote_images": self.allow_remote_images,
            "offline": self.offline,
            "providers": [p.to_json() for p in self.providers],
            "routes": dict(sorted(self.routes.items())),
            "budget": self.budget.to_json(),
            "active_tasks": self.active_tasks(),
        }


# ---------------------------------------------------------------------- 解析

def _as_bool(value, rule: str, key: str) -> bool:
    if isinstance(value, bool):
        return value
    raise ConfigError(rule, f"{key} 必须是布尔值，收到 {value!r}")


def parse_image_config(data: dict | None) -> ImageConfig:
    data = data or {}
    unknown = set(data) - {
        "format",
        "image_format",
        "grayscale",
        "max_long_edge_px",
        "render_dpi",
        "retry_dpi",
        "max_pixels_per_page",
        "jpeg_quality",
    }
    if unknown:
        raise ConfigError("CFG-13", f"ai.providers[].image 存在未知键：{sorted(unknown)}")
    fmt = data.get("format", data.get("image_format", "png"))
    if fmt not in ("png", "jpeg"):
        raise ConfigError("CFG-14", f"image.format 只支持 png/jpeg，收到 {fmt!r}")
    cfg = ImageConfig(
        image_format=fmt,
        grayscale=bool(data.get("grayscale", True)),
        max_long_edge_px=int(data.get("max_long_edge_px", 2000)),
        render_dpi=int(data.get("render_dpi", 200)),
        retry_dpi=int(data.get("retry_dpi", 300)),
        max_pixels_per_page=int(data.get("max_pixels_per_page", 25_000_000)),
        jpeg_quality=int(data.get("jpeg_quality", 85)),
    )
    if not 200 <= cfg.max_long_edge_px <= 8000:
        raise ConfigError("CFG-14", "image.max_long_edge_px 必须在 200–8000 之间")
    if not 50 <= cfg.render_dpi <= 1200 or not 50 <= cfg.retry_dpi <= 1200:
        raise ConfigError("CFG-14", "image.render_dpi/retry_dpi 必须在 50–1200 之间")
    return cfg


def parse_provider(data: dict) -> ProviderConfig:
    if not isinstance(data, dict):
        raise ConfigError("CFG-13", "ai.providers[] 必须是映射")
    known = {
        "name", "enabled", "protocol", "api_url", "api_key_env", "model",
        "custom_headers", "extra_body", "timeout_seconds", "max_retries",
        "backoff_seconds", "max_requests_per_minute", "prompt_version",
        "structured_output", "image", "anthropic_version", "max_output_tokens",
        "temperature",
    }
    unknown = set(data) - known
    if unknown:
        raise ConfigError("CFG-13", f"ai.providers[] 存在未知键：{sorted(unknown)}")

    name = data.get("name")
    if not name or not isinstance(name, str):
        raise ConfigError("CFG-18", "ai.providers[].name 必须为非空字符串")

    protocol_raw = data.get("protocol")
    protocol: AiProtocol | None = None
    if protocol_raw not in (None, ""):
        try:
            protocol = AiProtocol(protocol_raw)
        except ValueError:
            allowed = [p.value for p in AiProtocol]
            raise ConfigError(
                "CFG-14",
                f"provider {name} 的 protocol={protocol_raw!r} 不在允许范围 {allowed}",
            ) from None

    structured_raw = data.get("structured_output", "auto")
    try:
        structured = StructuredMode(structured_raw)
    except ValueError:
        raise ConfigError(
            "CFG-14",
            f"provider {name} 的 structured_output={structured_raw!r} 非法，"
            f"允许 {[m.value for m in StructuredMode]}",
        ) from None

    headers = data.get("custom_headers") or {}
    if not isinstance(headers, dict):
        raise ConfigError("CFG-16", f"provider {name} 的 custom_headers 必须是映射")
    for key, value in headers.items():
        if str(key).lower() in RESERVED_HEADERS:
            raise ConfigError(
                "CFG-16",
                f"provider {name} 的 custom_headers 不得覆盖保留头 {key!r}",
            )
        if not isinstance(value, str):
            raise ConfigError("CFG-16", f"custom_headers[{key}] 必须是字符串")
        if _SECRET_LITERAL.match(value.strip()):
            raise ConfigError(
                "CFG-15",
                f"custom_headers[{key}] 疑似包含密钥字面量，请改用 api_key_env",
            )

    for key in ("api_key", "apikey", "key", "token", "secret"):
        if key in data:
            raise ConfigError("CFG-15", f"provider {name} 不得包含 {key}，只允许 api_key_env")

    api_key_env = data.get("api_key_env")
    if api_key_env is not None and not isinstance(api_key_env, str):
        raise ConfigError("CFG-15", "api_key_env 必须是环境变量名字符串")
    if isinstance(api_key_env, str) and _SECRET_LITERAL.match(api_key_env.strip()):
        raise ConfigError(
            "CFG-15", "api_key_env 看起来是密钥本身而不是环境变量名"
        )

    backoff = data.get("backoff_seconds", [1.0, 4.0])
    if isinstance(backoff, (int, float)):
        backoff = [float(backoff)]
    if not isinstance(backoff, (list, tuple)) or not all(
        isinstance(x, (int, float)) and x >= 0 for x in backoff
    ):
        raise ConfigError("CFG-14", "backoff_seconds 必须是非负数数组")

    prov = ProviderConfig(
        name=name,
        enabled=_as_bool(data.get("enabled", False), "CFG-14", f"providers[{name}].enabled"),
        protocol=protocol,
        api_url=(data.get("api_url") or None),
        api_key_env=api_key_env,
        model=(data.get("model") or None),
        custom_headers={str(k): str(v) for k, v in headers.items()},
        extra_body=dict(data.get("extra_body") or {}),
        timeout_seconds=float(data.get("timeout_seconds", 60.0)),
        max_retries=int(data.get("max_retries", 2)),
        backoff_seconds=tuple(float(x) for x in backoff),
        max_requests_per_minute=(
            None
            if data.get("max_requests_per_minute") in (None, 0)
            else int(data["max_requests_per_minute"])
        ),
        prompt_version=str(data.get("prompt_version", "1")),
        structured_output=structured,
        image=parse_image_config(data.get("image")),
        anthropic_version=str(data.get("anthropic_version", "2023-06-01")),
        max_output_tokens=int(data.get("max_output_tokens", 4096)),
        temperature=(
            None if data.get("temperature") is None else float(data.get("temperature", 0.0))
        ),
    )
    if prov.max_retries < 0 or prov.max_retries > 10:
        raise ConfigError("CFG-14", "max_retries 必须在 0–10 之间")
    if prov.timeout_seconds <= 0:
        raise ConfigError("CFG-14", "timeout_seconds 必须为正数")
    return prov


def validate_enabled_provider(prov: ProviderConfig, ai: AiConfig) -> None:
    """只对**启用且被路由使用**的 provider 做强校验（CFG-14/15/17）。"""
    if prov.protocol is None:
        raise ConfigError(
            "CFG-14",
            f"provider {prov.name} 已启用但未选择 protocol，"
            f"可选 {[p.value for p in AiProtocol]}",
        )
    if prov.api_url and _SECRET_LITERAL.match(prov.api_url.strip()):
        # 实际踩过的坑：把密钥粘到了 api_url。必须给出明确指引，
        # 否则用户只会看到「api_url 必须是 http(s)」而不知道错在哪。
        raise ConfigError(
            "CFG-15",
            f"provider {prov.name} 的 api_url 看起来是一个密钥（以 "
            f"{prov.api_url.strip()[:3]!r} 开头，长度 {len(prov.api_url.strip())}）。"
            f"api_url 应填端点基址（如 https://api.example.com/v1）；"
            f"密钥请写进 {prov.api_key_env or 'EBOOK_AI_API_KEY'} 环境变量或 --env-file 指向的文件。",
        )
    if not prov.api_url:
        raise ConfigError(
            "CFG-14",
            f"provider {prov.name} 已启用但 api_url 为空（需填端点基址，"
            f"如 https://api.openai.com/v1）",
        )
    parsed = urlparse(prov.api_url)
    if parsed.scheme not in ("http", "https"):
        raise ConfigError("CFG-14", f"api_url 必须是 http(s)：{prov.api_url}")
    if parsed.scheme == "http" and not prov.is_loopback:
        raise ConfigError(
            "CFG-14",
            f"provider {prov.name} 的 api_url 使用明文 http 且非回环地址，已拒绝（SEC-06）",
        )
    if not prov.is_loopback:
        if not prov.api_key_env:
            raise ConfigError(
                "CFG-15", f"provider {prov.name} 为远程端点，必须配置 api_key_env"
            )
        if not prov.api_key():
            raise ConfigError(
                "CFG-15",
                f"环境变量 {prov.api_key_env} 未设置或为空（provider {prov.name}）",
            )
        if not ai.allow_remote_images:
            raise ConfigError(
                "CFG-17",
                f"provider {prov.name} 为远程端点，发送页图需显式设置 "
                f"ai.allow_remote_images: true（需求 13.3）",
            )


def parse_ai_config(data: dict | None, *, offline: bool = False) -> AiConfig:
    """解析 `ai:` 配置段并做全部语义校验。"""
    data = data or {}
    unknown = set(data) - {"enabled", "allow_remote_images", "providers", "routes", "budget"}
    if unknown:
        raise ConfigError("CFG-13", f"ai 段存在未知键：{sorted(unknown)}")

    providers = tuple(parse_provider(p) for p in (data.get("providers") or []))
    names = [p.name for p in providers]
    if len(names) != len(set(names)):
        raise ConfigError("CFG-18", f"ai.providers[].name 重复：{names}")

    routes_raw = data.get("routes") or {}
    if not isinstance(routes_raw, dict):
        raise ConfigError("CFG-13", "ai.routes 必须是映射")
    valid_tasks = {t.value for t in VisionTask}
    routes: dict[str, str | None] = {}
    for task, target in routes_raw.items():
        if task not in valid_tasks:
            raise ConfigError(
                "CFG-18", f"ai.routes 含未知任务 {task!r}，允许 {sorted(valid_tasks)}"
            )
        if target in (None, ""):
            routes[task] = None
            continue
        if target not in names:
            raise ConfigError(
                "CFG-18", f"ai.routes[{task}] 指向未定义的 provider {target!r}"
            )
        routes[task] = str(target)

    budget_raw = data.get("budget") or {}
    unknown_b = set(budget_raw) - {
        "max_calls_per_book",
        "max_calls_per_run",
        "max_tokens_per_book",
        "max_tokens_per_run",
    }
    if unknown_b:
        raise ConfigError("CFG-13", f"ai.budget 存在未知键：{sorted(unknown_b)}")
    budget = BudgetConfig(
        max_calls_per_book=budget_raw.get("max_calls_per_book", 20),
        max_calls_per_run=budget_raw.get("max_calls_per_run", 200),
        max_tokens_per_book=budget_raw.get("max_tokens_per_book", 200_000),
        max_tokens_per_run=budget_raw.get("max_tokens_per_run"),
    )

    ai = AiConfig(
        enabled=_as_bool(data.get("enabled", False), "CFG-14", "ai.enabled"),
        allow_remote_images=_as_bool(
            data.get("allow_remote_images", False), "CFG-14", "ai.allow_remote_images"
        ),
        providers=providers,
        routes=routes,
        budget=budget,
        offline=offline,
    )

    if ai.enabled:
        used = {name for name in routes.values() if name}
        for prov in providers:
            if prov.name in used and prov.enabled:
                if offline and not prov.is_loopback:
                    continue  # CFG-19：离线时禁用远程 provider 而非报错
                validate_enabled_provider(prov, ai)
    return ai


def load_env_file(path: str | None) -> list[str]:
    """加载 `KEY=VALUE` 形式的密钥文件到环境变量，返回被设置的变量名。

    只返回**变量名**，绝不返回或记录值（SEC-05）。已存在的同名环境变量不覆盖，
    便于用 shell 里的临时值覆盖文件内容。
    """
    if not path:
        return []
    import os as _os

    if not _os.path.isfile(path):
        raise ConfigError("CFG-15", f"密钥文件不存在：{path}")
    mode = _os.stat(path).st_mode & 0o777
    names: list[str] = []
    with open(path, encoding="utf-8") as fh:
        for lineno, raw in enumerate(fh, start=1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export ") :].strip()
            if "=" not in line:
                raise ConfigError("CFG-15", f"{path}:{lineno} 不是 KEY=VALUE 形式")
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if not key:
                raise ConfigError("CFG-15", f"{path}:{lineno} 变量名为空")
            if not value or value.startswith("在此"):
                continue  # 占位符未填，视为未提供
            _os.environ.setdefault(key, value)
            names.append(key)
    if mode & 0o077:
        # 不阻断，但要提醒：密钥文件对同机其他用户可读
        names.append(f"__warning_permissive_mode:{oct(mode)}")
    return names


def load_ai_config_file(path: str | None, *, offline: bool = False) -> AiConfig:
    """从 YAML 文件读取 `ai:` 段。

    安全加载（SEC-01）：`yaml.safe_load` + 重复键检测；未提供路径时返回全关配置。
    """
    if not path:
        return AiConfig(offline=offline)
    import io
    import os as _os

    if not _os.path.isfile(path):
        raise ConfigError("CFG-13", f"配置文件不存在：{path}")
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover
        raise ConfigError("CFG-13", f"读取 YAML 需要 PyYAML：{exc}") from exc

    class _StrictLoader(yaml.SafeLoader):
        pass

    def _no_duplicates(loader, node, deep=False):
        mapping = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node, deep=deep)
            if key in mapping:
                raise ConfigError("CFG-13", f"配置存在重复键：{key!r}（{path}）")
            mapping[key] = loader.construct_object(value_node, deep=deep)
        return mapping

    _StrictLoader.add_constructor(
        yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _no_duplicates
    )
    with io.open(path, encoding="utf-8") as fh:
        data = yaml.load(fh, Loader=_StrictLoader) or {}
    if not isinstance(data, dict):
        raise ConfigError("CFG-13", f"配置根节点必须是映射：{path}")
    return parse_ai_config(data.get("ai"), offline=offline)


def model_config(model: str, *, offline: bool = False) -> AiConfig:
    """使用显式选择的 OpenAI Chat 兼容模型，密钥留在进程环境。"""
    if offline:
        return AiConfig(offline=True)
    url = os.environ.get('API_URL', '').strip().rstrip('/').removesuffix('/chat/completions')
    parts = urlparse(url)
    if not parts.hostname or parts.username is not None or parts.query or parts.fragment:
        raise ConfigError('CFG-14', '请设置 API_URL 为不含凭据、查询参数或片段的接口基址')
    if not model.strip():
        raise ConfigError('CFG-14', '模型名称不能为空')
    return parse_ai_config({
        'enabled': True, 'allow_remote_images': True,
        'providers': [{
            'name': 'env', 'enabled': True, 'protocol': 'openai_chat',
            'api_url': url, 'api_key_env': 'API_KEY', 'model': model.strip(),
            'structured_output': 'prompt_fallback', 'max_retries': 0,
            'custom_headers': {'User-Agent': 'ebkit/0.1.0'},
            'timeout_seconds': 90,
        }],
        'routes': {'copyright_fields': 'env', 'ocr_page': 'env'},
    })


def disable_remote(ai: AiConfig) -> AiConfig:
    """`--offline` 用：保留回环 provider，其余全部失效（CFG-19）。"""
    return replace(ai, offline=True)
